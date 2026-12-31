import type { ApproveDraftExpenseInput, ExpenseDraftRow } from '$lib/types/expense-draft';
import { toISODateOnly } from '$lib/utils/dates';
export const taiwanDay = (ts: string) => toISODateOnly(new Date(Date.parse(ts) + 8 * 3600000));
export function midnight(day: string) {
	const ts = day + 'T00:00:00+08:00';
	if (
		!/^\d{4}-\d{2}-\d{2}$/.test(day) ||
		taiwanDay(ts) !== day ||
		day > taiwanDay(new Date().toISOString())
	) {
		throw new Error('日期無效，不能是未來日期。');
	}
	return ts;
}
const formatter = new Intl.DateTimeFormat('zh-TW', {
	timeZone: 'Asia/Taipei',
	dateStyle: 'short',
	timeStyle: 'short'
});
export const time = (ts: string) => formatter.format(new Date(ts));
export const money = (amount: number) => '$' + amount.toLocaleString('zh-TW');
export function source(
	d: Pick<ExpenseDraftRow, 'created_by_email' | 'created_at'>,
	members: Record<string, { name: string }>,
	compact = false
) {
	const name = members[d.created_by_email]?.name || d.created_by_email;
	return (
		'來源：' +
		(compact ? 'MCP · ' + name : name + ' · MCP agent 提出') +
		' · ' +
		time(d.created_at)
	);
}
export function equalShares(amount: number, selected: string[], allowed: string[]) {
	const emails = selected.filter((email) => allowed.includes(email));
	return Object.fromEntries(
		emails.map((email, i) => [
			email,
			Math.floor(amount / emails.length) + Number(i < amount % emails.length)
		])
	);
}
export function editPayload(
	input: Omit<ApproveDraftExpenseInput, 'currency' | 'ts'> & { day: string },
	me: string,
	members: string[],
	categories: string[]
): ApproveDraftExpenseInput {
	const { amount, scope, category_id, day } = input;
	const note = input.note.trim();
	if (!note) {
		throw new Error('請填寫支出說明。');
	}
	if (!Number.isInteger(amount) || amount <= 0 || amount > 9999999999) {
		throw new Error('金額必須為正整數，最多 10 位數。');
	}
	if (!categories.includes(category_id)) {
		throw new Error('分類無效，請重新選擇。');
	}
	const payer_email = scope === 'personal' ? me : input.payer_email;
	const shares_json = scope === 'personal' ? { [me]: amount } : input.shares_json;
	if (!members.includes(payer_email)) {
		throw new Error('請選擇付款人。');
	}
	const entries = Object.entries(shares_json);
	if (
		(scope === 'household' && entries.length < 2) ||
		entries.some(([email, n]) => !members.includes(email) || !Number.isInteger(n) || n < 0) ||
		entries.reduce((sum, [, n]) => sum + n, 0) !== amount
	) {
		throw new Error('分攤設定無效，家庭支出需至少兩人且分攤總和須等於金額。');
	}
	return {
		note,
		amount,
		scope,
		category_id,
		payer_email,
		shares_json,
		currency: 'TWD',
		ts: midnight(day)
	};
}

export function liveTargets(
	rows: Pick<ExpenseDraftRow, 'id' | 'expires_at'>[],
	selected: string[]
) {
	return rows
		.filter((d) => selected.includes(d.id) && Date.parse(d.expires_at) > Date.now())
		.map((d) => d.id);
}
export function scheduleHighlight(id: string, handled: Set<string>, scroll: () => void) {
	if (handled.has(id)) {
		return;
	}
	const frame = requestAnimationFrame(() => {
		handled.add(id);
		scroll();
	});
	return () => cancelAnimationFrame(frame);
}
