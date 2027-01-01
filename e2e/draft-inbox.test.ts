import { test, expect, type Page } from '@playwright/test';
const base = process.env.BASE_PATH ?? '';
const host = process.env.PUBLIC_SUPABASE_URL ?? 'https://synthetic.supabase.co';
const email = 'a@example.test';
const category_id = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const ts = '2025-01-01T00:00:00+08:00';
const expense = {
	amount: 8,
	scope: 'personal',
	currency: 'TWD',
	ts,
	payer_email: email,
	shares_json: { [email]: 8 },
	category_id
};
test.use({
	viewport: { width: 390, height: 844 },
	timezoneId: 'Asia/Taipei',
	serviceWorkers: 'block'
});
async function setup(page: Page, delay = false, empty = false) {
	const user = {
		id: 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
		email,
		aud: 'authenticated',
		role: 'authenticated',
		user_metadata: { name: 'Synthetic' }
	};
	await page.addInitScript(
		({ key, user }) =>
			localStorage.setItem(
				key,
				JSON.stringify({
					user,
					access_token: 'synthetic-jwt',
					refresh_token: 'synthetic-refresh',
					expires_at: 4102444800,
					expires_in: 3600,
					token_type: 'bearer'
				})
			),
		{ key: 'sb-' + new URL(host).hostname.split('.')[0] + '-auth-token', user }
	);
	const members = [email, 'b@example.test', 'c@example.test'];
	let rows = (empty ? [] : ['午餐', '車票', '茶', '咖啡']).map((note, i) => ({
		...expense,
		note,
		id: String(i),
		status: 'pending',
		created_at: ts,
		created_by_email: email,
		expires_at: '2099-01-01',
		possible_duplicate: i === 0,
		...(i === 2
			? {
					scope: 'household',
					payer_email: 'former@example.test',
					shares_json: {
						[email]: 2,
						[members[1]]: 2,
						[members[2]]: 2,
						'gone@example.test': 2
					}
				}
			: {})
	}));
	const calls: { path: string; body: unknown }[] = [];
	const gate = Promise.withResolvers<void>();
	await page.route('**/*', async (route) => {
		const req = route.request();
		const url = new URL(req.url());
		if (url.hostname === 'localhost') {
			return route.continue();
		}
		if (url.origin !== host) {
			return route.abort();
		}
		const path = url.pathname.split('/').at(-1);
		if (path === 'user') {
			return route.fulfill({ json: user });
		}
		if (path === 'app_settings') {
			return route.fulfill({ json: [{ id: true, allowed_emails: members }] });
		}
		if (path === 'categories') {
			return route.fulfill({
				json: [{ id: category_id, name: '餐飲', kind: 'expense', sort_order: 1 }]
			});
		}
		if (path === 'expense_drafts') {
			return route.fulfill({
				json: url.searchParams.get('status') === 'eq.pending' ? rows : []
			});
		}
		if (path === 'expenses') {
			expect(req.method()).toBe('GET');
		}
		if (path === 'approve_expense_draft' || path === 'reject_expense_draft') {
			const body = req.postDataJSON();
			calls.push({ path, body });
			if (delay) {
				await gate.promise;
			}
			if (delay || body.p_draft_id === '3') {
				return route.fulfill({ status: 400, json: { message: 'draft_expired' } });
			}
			const row = rows.find((d) => d.id === body.p_draft_id)!;
			rows = rows.filter((d) => d !== row);
			return route.fulfill({
				json: {
					...row,
					...body.p_expense,
					status: path.startsWith('approve') ? 'approved' : 'rejected',
					reject_reason: body.p_reason ?? null,
					...(row.id === '2' ? { amount: 18 } : {})
				}
			});
		}
		return route.fulfill({ json: [] });
	});
	await page.goto('http://localhost:4173' + base + '/');
	const bell = page.getByRole('button', {
		name: empty ? '通知' : '通知，4 筆草稿待審核',
		exact: true
	});
	await expect(bell).toBeVisible();
	return { bell, calls, release: gate.resolve };
}
test('bell, highlighted draft, edited approval, rejection and partial batch', async ({ page }) => {
	const { bell, calls } = await setup(page);
	await expect(bell).toHaveText('4');
	await page.getByLabel('Switch theme').click();
	await bell.click();
	const panel = page.getByRole('region', { name: '草稿通知' });
	await expect(panel).toBeVisible();
	await page.keyboard.press('Escape');
	await expect(panel).toBeHidden();
	await expect(bell).toBeFocused();
	await bell.press('Enter');
	await panel.getByText(/查看全部/).press('Tab');
	await expect(panel).toBeHidden();
	await bell.press('Space');
	await panel.getByText('午餐').click();
	await expect(page).toHaveURL('http://localhost:4173' + base + '/drafts?highlight=0');
	const card = page.locator('#draft-0');
	await expect(card).toHaveClass(/draft-highlight/);
	await card.getByText('修改後通過').click();
	const dialog = page.getByRole('dialog');
	await expect(dialog.getByText('修改草稿')).toBeVisible();
	await expect(dialog.locator('#scope-household')).toBeDisabled();
	await dialog.getByLabel('帳目內容').fill('新午餐');
	await dialog.getByText('儲存並通過').click();
	await expect(dialog).toBeHidden();
	expect(calls[0]).toEqual({
		path: 'approve_expense_draft',
		body: { p_draft_id: '0', p_expense: { ...expense, note: '新午餐' } }
	});
	await page.locator('#draft-1').getByText('拒絕', { exact: true }).click();
	await dialog.getByLabel(/拒絕原因/).fill('重複');
	await dialog.getByText('確認拒絕').click();
	await expect(dialog).toBeHidden();
	expect(calls[1]).toEqual({
		path: 'reject_expense_draft',
		body: { p_draft_id: '1', p_reason: '重複' }
	});
	await page.getByText('選取', { exact: true }).click();
	await page.getByText('全選', { exact: true }).click();
	const batch = page.getByText('批次通過 (2)');
	const bar = await batch.locator('..').boundingBox();
	const nav = await page.locator('.glass-nav').boundingBox();
	expect(bar!.y + bar!.height).toBeCloseTo(nav!.y, 0);
	await batch.click();
	await expect(
		page.getByRole('status').filter({ hasText: '成功 1 筆，失敗 1 筆' })
	).toContainText('咖啡：此草稿已超過 30 天');
	await expect(page.getByText(/茶：此草稿已由/)).toBeVisible();
	await page.getByText('已處理', { exact: true }).click();
	await page.getByText(/待審核 \(/).click();
	await expect(page.getByText('選取', { exact: true })).toBeVisible();
});
for (const edit of [true, false]) {
	test(
		'pending ' +
			(edit ? 'edit' : 'reject') +
			' resists dismissal, shows failure and can reopen',
		async ({ page }) => {
			const { bell, calls, release } = await setup(page, true);
			await bell.click();
			await page.getByText(/查看全部/).click();
			const card = page.locator('#draft-0');
			await card.getByText(edit ? '修改後通過' : '拒絕', { exact: true }).click();
			const dialog = page.getByRole('dialog');
			await dialog.getByText(edit ? '儲存並通過' : '確認拒絕').click();
			await expect.poll(() => calls.length).toBe(1);
			await page.keyboard.press('Escape');
			await page.mouse.click(3, 3);
			await expect(dialog).toBeVisible();
			await expect(dialog.getByRole('button', { name: 'Close' })).toHaveCount(0);
			release();
			await expect(dialog.getByRole('alert')).toContainText('已超過 30 天');
			await dialog.getByText('取消', { exact: true }).click();
			await card.getByText(edit ? '拒絕' : '修改後通過', { exact: true }).click();
			await expect(dialog.getByText(edit ? '確認拒絕' : '儲存並通過')).toBeVisible();
		}
	);
}
test('locked household editor warns about former members and splits in allowed order', async ({
	page
}) => {
	const { bell } = await setup(page);
	await bell.click();
	await page.getByText(/查看全部/).click();
	await page.locator('#draft-2').getByText('修改後通過').click();
	const dialog = page.getByRole('dialog');
	await expect(dialog.locator('#scope-personal')).toBeDisabled();
	await expect(dialog.getByText(/former@example.test/)).toBeVisible();
	await expect(dialog.getByText(/gone@example.test/)).toBeVisible();
	await expect(dialog.getByText('合計：6 / 金額：8')).toBeVisible();
	await dialog.locator('#amount-input').fill('0');
	await expect(dialog.getByText('平分')).toBeDisabled();
	await dialog.locator('#amount-input').fill('8');
	await dialog.getByText('平分').click();
	await expect(dialog.locator('#draft-share-0')).toHaveValue('4');
	await expect(dialog.getByText('合計：8 / 金額：8')).toBeVisible();
});
test('empty bell links to history', async ({ page }) => {
	const { bell } = await setup(page, false, true);
	await bell.click();
	await page.getByText('查看已處理紀錄').click();
	await expect(page).toHaveURL('http://localhost:4173' + base + '/drafts?tab=history');
});
