import ExpenseDrawerContent from '../ExpenseDrawerContent.svelte';
import { render } from 'svelte/server';
import DraftNotificationBell from './DraftNotificationBell.svelte';
import { accountIdentity } from '$lib/stores/session.store';

import { expect, it, vi } from 'vitest';
import { liveTargets, scheduleHighlight, source, midnight, taiwanDay, editPayload } from './drafts';
it('shows only the mapped creator and generic MCP attribution', () => {
	const row = {
		created_by_email: 'a',
		source_client_id: 'Claude ChatGPT',
		created_at: '2025-01-01T16:10:00Z'
	};
	for (const compact of [true, false]) {
		const label = source(row, { a: { name: '小明' } }, compact);
		expect(label).toContain(compact ? 'MCP · 小明' : '小明 · MCP agent 提出');
		expect(label).not.toMatch(/Claude|ChatGPT/);
	}
	expect(source(row, {})).toContain('來源：a ·');
});
it('round trips Taipei midnight across a UTC month boundary', () => {
	expect(midnight('2025-02-01')).toBe('2025-02-01T00:00:00+08:00');
	expect(taiwanDay('2025-01-31T16:00:00Z')).toBe('2025-02-01');
});
it.each(['2025-02-29', '9999-01-01', 'invalid'])('rejects invalid or future day %s', (day) =>
	expect(() => midnight(day)).toThrow()
);
const input = {
	scope: 'household' as const,
	amount: 5,
	day: '2025-01-01',
	note: ' 茶 ',
	category_id: 'c',
	payer_email: 'b',
	shares_json: { a: 3, b: 2 }
};
const build = (changes: Partial<Parameters<typeof editPayload>[0]>) =>
	editPayload({ ...input, ...changes }, 'a', ['a', 'b'], ['c']);
it('preserves integer totals and locks personal splits', () => {
	expect(build({})).toMatchObject({ note: '茶', currency: 'TWD', shares_json: { a: 3, b: 2 } });
	expect(build({ scope: 'personal' })).toMatchObject({ payer_email: 'a', shares_json: { a: 5 } });
});
it.each<Parameters<typeof build>[0]>([
	{ note: ' ' },
	{ amount: 0 },
	{ amount: 1.5 },
	{ category_id: 'x' },
	{ payer_email: 'x' },
	{ shares_json: { a: 5 } },
	{ shares_json: { a: 1, b: 2 } },
	{ shares_json: { a: 6, b: -1 } },
	{ shares_json: { a: 1, x: 4 } }
])('rejects invalid edits %j', (changes) => expect(() => build(changes)).toThrow());
it('reconciles selected IDs against pending and unexpired rows down to zero', () => {
	const selected = ['a', 'b', 'c'];
	expect(
		liveTargets(
			[
				{ id: 'a', expires_at: '2099-01-01' },
				{ id: 'b', expires_at: '2000-01-01' }
			],
			selected
		)
	).toEqual(['a']);
	expect(liveTargets([], selected)).toEqual([]);
});
it('cancels navigation frames and scrolls once per handled highlight', () => {
	const scroll = vi.fn();
	const handled = new Set<string>();
	const frames = new Map<number, () => void>();
	vi.stubGlobal('requestAnimationFrame', (fn: () => void) => {
		frames.set(1, fn);
		return 1;
	});
	vi.stubGlobal('cancelAnimationFrame', (id: number) => frames.delete(id));
	try {
		scheduleHighlight('a', handled, scroll)?.();
		expect(frames.size).toBe(0);
		scheduleHighlight('a', handled, scroll);
		frames.get(1)?.();
		frames.clear();
		scheduleHighlight('a', handled, scroll);
		expect(frames.size).toBe(0);
		expect(scroll).toHaveBeenCalledTimes(1);
	} finally {
		vi.unstubAllGlobals();
	}
});
it('distinguishes replacement accounts with the same email and falls back when IDs are absent', () => {
	expect(accountIdentity({ id: 'a', email: 'same' })).not.toBe(
		accountIdentity({ id: 'b', email: 'same' })
	);
	expect(accountIdentity({ email: 'same' })).toBe('same');
	expect(accountIdentity(null)).toBeNull();
});

const badge = vi.hoisted(() => ({ count: 0 }));
vi.mock('$lib/stores/expense-drafts.store', () => ({
	pendingCount: {
		subscribe(fn: (n: number) => void) {
			fn(badge.count);
			return () => {};
		}
	}
}));
vi.mock('$lib/stores/appSetting.store', async () => {
	const { readable } = await import('svelte/store');
	return { allowedUsers: readable(['a', 'b']), allowedUserInfo: readable({}) };
});
vi.mock('$lib/data/expenses.fetcher', () => ({}));

it.each([0, 4, 100])('renders the accessible bell with %i pending drafts', (count) => {
	badge.count = count;
	const { body } = render(DraftNotificationBell);
	expect(body).toContain(
		'aria-label="' + (count ? '通知，' + count + ' 筆草稿待審核' : '通知') + '"'
	);
	expect(body.includes('bg-red-600')).toBe(count > 0);
	if (count) {
		expect(body).toContain(count > 99 ? '99+' : String(count));
	}
});
it('renders locked review controls, current totals and both former member warnings', () => {
	const { body } = render(ExpenseDrawerContent, {
		props: {
			initialExpense: {
				scope: 'household',
				note: '<b>茶</b>',
				amount: 8,
				payer_email: 'old-payer',
				shares_json: { a: 2, b: 3, 'old-member': 3 }
			},
			onReview: vi.fn(),
			submitLabel: '儲存並通過',
			disableSubmitUntilChanged: false
		}
	});
	expect(body).toContain('儲存並通過');
	expect(body).not.toContain('已結清');
	expect(body).not.toContain('<b>茶</b>');
	expect(body).toContain('old-payer');
	expect(body).toContain('old-member');
	expect(body.replace(/<!--.*?-->/g, '')).toContain('合計：5 / 金額：8');
	for (const scope of ['personal', 'household']) {
		expect(body.match(new RegExp('<[^>]*id="scope-' + scope + '"[^>]*>'))?.[0]).toContain(
			'disabled'
		);
	}
});
