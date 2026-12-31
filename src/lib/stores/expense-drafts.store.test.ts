import { beforeEach, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import * as store from './expense-drafts.store';
const api = vi.hoisted(() => ({
	fetchPendingExpenseDrafts: vi.fn(),
	fetchProcessedExpenseDrafts: vi.fn(),
	approveExpenseDraft: vi.fn(),
	rejectExpenseDraft: vi.fn(),
	formatDraftRpcError: vi.fn(() => '已過期'),
	clearMonthlyBalancesCache: vi.fn(),
	forceRefetchMonthlyExpenses: vi.fn(),
	markMonthNeedsRevalidation: vi.fn()
}));
vi.mock('$lib/data/expense-drafts.fetcher', () => api);
vi.mock('$lib/data/expenses.fetcher', () => api);
vi.mock('$lib/cache/monthlyBalances', () => api);
vi.mock('./expenses.store', () => api);
const row = { id: 'a', expires_at: '2099-01-01', ts: '2025-01-31T16:00:00Z' };
beforeEach(() => {
	store.clearAll();
	vi.clearAllMocks();
	api.fetchPendingExpenseDrafts.mockResolvedValue([]);
	api.fetchProcessedExpenseDrafts.mockResolvedValue([]);
	api.approveExpenseDraft.mockResolvedValue({ ...row, status: 'approved' });
	api.rejectExpenseDraft.mockResolvedValue({ ...row, status: 'rejected' });
	api.forceRefetchMonthlyExpenses.mockResolvedValue(true);
});
it('deduplicates overlapping refreshes and excludes expired rows', async () => {
	api.fetchPendingExpenseDrafts.mockResolvedValueOnce([
		row,
		{ ...row, expires_at: '2000-01-01' }
	]);
	const load = store.loadPendingDrafts();
	expect(get(store.loadingPending)).toBe(true);
	expect(store.loadPendingDrafts({ force: true })).toBe(load);
	await load;
	await store.loadPendingDrafts();
	expect(api.fetchPendingExpenseDrafts).toHaveBeenCalledTimes(1);
	expect(get(store.pendingCount)).toBe(1);
	await store.loadPendingDrafts({ force: true });
	expect(get(store.pendingCount)).toBe(0);
	expect(get(store.loadingPending)).toBe(false);
});
it('refreshes approved Taiwan month, balances and opened history', async () => {
	await store.loadProcessedDrafts();
	await store.approveDraft('a');
	expect(api.approveExpenseDraft).toHaveBeenCalledWith('a', undefined);
	expect(api.forceRefetchMonthlyExpenses).toHaveBeenCalledWith(
		'2025-02',
		0,
		expect.any(Function)
	);
	expect(api.clearMonthlyBalancesCache).toHaveBeenCalledTimes(1);
	expect(api.fetchPendingExpenseDrafts).toHaveBeenCalledTimes(1);
	expect(api.fetchProcessedExpenseDrafts).toHaveBeenCalledTimes(2);
});
it('rejects without expense refresh and leaves history lazy', async () => {
	await store.rejectDraft('a', 'why');
	expect(api.rejectExpenseDraft).toHaveBeenCalledWith('a', 'why');
	expect(api.fetchPendingExpenseDrafts).toHaveBeenCalledTimes(1);
	expect(api.fetchProcessedExpenseDrafts).not.toHaveBeenCalled();
	expect(api.clearMonthlyBalancesCache).not.toHaveBeenCalled();
});
it.each([true, false])('continues after a failed batch item (approve=%s)', async (approve) => {
	const rpc = approve ? api.approveExpenseDraft : api.rejectExpenseDraft;
	rpc.mockRejectedValueOnce(new Error('draft_expired'));
	const ids = ['a', 'b', 'c'];
	const result = await (approve
		? store.batchApproveDrafts(ids)
		: store.batchRejectDrafts(ids, 'reason'));
	expect(result).toEqual({ succeeded: ['b', 'c'], failed: [{ id: 'a', message: '已過期' }] });
	expect(api.fetchPendingExpenseDrafts).toHaveBeenCalledTimes(1);
	expect(api.forceRefetchMonthlyExpenses).toHaveBeenCalledTimes(approve ? 1 : 0);
	expect(api.clearMonthlyBalancesCache).toHaveBeenCalledTimes(approve ? 1 : 0);
	if (!approve) {
		expect(rpc).toHaveBeenLastCalledWith('c', 'reason');
	}
});
it('separates sync failures from successful approvals', async () => {
	api.forceRefetchMonthlyExpenses.mockResolvedValueOnce(false);
	await store.approveDraft('a');
	expect(api.markMonthNeedsRevalidation).toHaveBeenCalledWith('2025-02');
	expect(get(store.error)).toContain('已入帳');
});
it('drops outstanding results on sign-out and resets errors and history', async () => {
	api.fetchPendingExpenseDrafts.mockRejectedValueOnce(new Error());
	api.fetchProcessedExpenseDrafts.mockResolvedValueOnce([row]);
	await Promise.all([store.loadPendingDrafts(), store.loadProcessedDrafts()]);
	expect(get(store.error)).toBeTruthy();
	expect(get(store.processedDrafts)).toHaveLength(1);
	api.fetchPendingExpenseDrafts.mockResolvedValueOnce([row]);
	const pending = store.loadPendingDrafts();
	store.clearAll();
	await pending;
	expect(get(store.pendingCount)).toBe(0);
	expect(get(store.processedDrafts)).toEqual([]);
	expect(get(store.loadingPending)).toBe(false);
	expect(get(store.error)).toBeNull();
});
it('does not let a stale query restore a reviewed row', async () => {
	let finish!: (rows: (typeof row)[]) => void;
	api.fetchPendingExpenseDrafts.mockReturnValueOnce(new Promise((resolve) => (finish = resolve)));
	const old = store.loadPendingDrafts();
	await store.rejectDraft('a');
	finish([row]);
	await old;
	expect(get(store.pendingCount)).toBe(0);
});
