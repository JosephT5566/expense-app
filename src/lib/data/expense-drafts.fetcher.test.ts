import { beforeEach, expect, it, vi } from 'vitest';
import * as api from './expense-drafts.fetcher';
const db = vi.hoisted(() => ({
	from: vi.fn().mockReturnThis(),
	select: vi.fn().mockReturnThis(),
	eq: vi.fn().mockReturnThis(),
	gt: vi.fn().mockReturnThis(),
	order: vi.fn().mockReturnThis(),
	in: vi.fn().mockReturnThis(),
	limit: vi.fn().mockReturnThis(),
	data: [{ id: 'a' }],
	rpc: vi.fn()
}));
vi.mock('$lib/supabase/supabaseClient', () => ({ supabase: db }));
beforeEach(() => {
	vi.clearAllMocks();
	db.rpc.mockResolvedValue({ data: db.data[0] });
});
it('only requests live pending rows, newest first', async () => {
	const start = Date.now();
	expect(await api.fetchPendingExpenseDrafts()).toEqual(db.data);
	expect(db.from).toHaveBeenCalledWith('expense_drafts');
	expect(db.select).toHaveBeenCalledWith('*');
	expect(db.eq).toHaveBeenCalledWith('status', 'pending');
	expect(db.gt).toHaveBeenCalledWith('expires_at', expect.any(String));
	const cutoff = Date.parse(db.gt.mock.calls[0][1]);
	expect(cutoff).toBeGreaterThanOrEqual(start);
	expect(cutoff).toBeLessThanOrEqual(Date.now());
	expect(db.order).toHaveBeenCalledWith('created_at', { ascending: false });
});
it('limits reviewed rows and breaks review ties by update time', async () => {
	expect(await api.fetchProcessedExpenseDrafts()).toEqual(db.data);
	expect(db.in).toHaveBeenCalledWith('status', ['approved', 'rejected']);
	expect(db.order.mock.calls).toEqual([
		['reviewed_at', { ascending: false, nullsFirst: false }],
		['updated_at', { ascending: false }]
	]);
	expect(db.limit).toHaveBeenCalledWith(50);
	await api.fetchProcessedExpenseDrafts(3);
	expect(db.limit).toHaveBeenLastCalledWith(3);
});
it('omits unchanged payloads and forwards edits', async () => {
	const expense = {
		amount: 1,
		scope: 'personal',
		currency: 'TWD',
		payer_email: 'a',
		shares_json: { a: 1 },
		ts: '2025-01-01T00:00:00+08:00',
		category_id: 'c',
		note: 'tea'
	} as const;
	expect(await api.approveExpenseDraft('a')).toEqual(db.data[0]);
	await api.approveExpenseDraft('a', expense);
	expect(db.rpc.mock.calls).toEqual([
		['approve_expense_draft', { p_draft_id: 'a' }],
		['approve_expense_draft', { p_draft_id: 'a', p_expense: expense }]
	]);
});
it.each([
	['  x ', 'x'],
	['  ', null],
	[undefined, null]
])('normalizes rejection reason %s', async (reason, expected) => {
	expect(await api.rejectExpenseDraft('a', reason)).toEqual(db.data[0]);
	expect(db.rpc).toHaveBeenCalledWith('reject_expense_draft', {
		p_draft_id: 'a',
		p_reason: expected
	});
});
it('propagates Supabase errors', async () => {
	db.rpc.mockResolvedValueOnce({ error: { message: 'draft_expired' } });
	await expect(api.approveExpenseDraft('a')).rejects.toEqual({ message: 'draft_expired' });
});
it.each([
	['draft_already_rejected', '此草稿已被拒絕'],
	['draft_already_approved', '此草稿已通過入帳'],
	['draft_expired', '30 天'],
	['draft_not_found', '找不到此草稿'],
	['Draft scope cannot change', '無法變更'],
	['web_session_required', '網頁登入'],
	['Invalid expense date', '未來日期'],
	['Invalid amount', '正整數'],
	['Invalid category', '分類無效'],
	['Invalid expense split', '分攤設定無效'],
	['Invalid share', '分攤設定無效'],
	['Invalid expense values', '欄位格式'],
	['Invalid expense fields', '欄位格式'],
	['unknown', '審核操作失敗']
])('translates %s', (message, expected) => {
	expect(api.formatDraftRpcError({ message })).toContain(expected);
	expect(api.formatDraftRpcError({ code: message })).toContain(expected);
});
