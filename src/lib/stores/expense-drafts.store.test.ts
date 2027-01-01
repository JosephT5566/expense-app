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
	clearExpenseCacheForMonth: vi.fn(),
	invalidateMonthLoads: vi.fn(),
	markMonthLoaded: vi.fn(),
	markMonthNeedsRevalidation: vi.fn()
}));
vi.mock('$lib/data/expense-drafts.fetcher', () => api);
vi.mock('$lib/data/expenses.fetcher', () => api);
vi.mock('$lib/cache/monthlyBalances', () => api);
vi.mock('$lib/cache/monthlyExpense', () => api);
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
	expect(result).toMatchObject({
		succeeded: ['b', 'c'],
		failed: [{ id: 'a', message: '已過期' }]
	});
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
	expect(api.clearExpenseCacheForMonth).toHaveBeenCalledWith('2025-02');
	expect(get(store.syncError)).toContain('已入帳');
});
it('drops outstanding results on sign-out and resets errors and history', async () => {
	api.fetchPendingExpenseDrafts.mockRejectedValueOnce(new Error());
	api.fetchProcessedExpenseDrafts.mockResolvedValueOnce([row]);
	await Promise.all([store.loadPendingDrafts(), store.loadProcessedDrafts()]);
	expect(get(store.pendingError)).toBeTruthy();
	expect(get(store.processedDrafts)).toHaveLength(1);
	api.fetchPendingExpenseDrafts.mockResolvedValueOnce([row]);
	const pending = store.loadPendingDrafts();
	store.clearAll();
	await pending;
	expect(get(store.pendingCount)).toBe(0);
	expect(get(store.processedDrafts)).toEqual([]);
	expect(get(store.loadingPending)).toBe(false);
	expect(get(store.pendingError)).toBeNull();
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
it('drops late RPC results and stops the batch on account replacement', async () => {
	const result = store.batchApproveDrafts(['a', 'b']);
	store.clearAll();
	expect(await result).toEqual({ succeeded: [], failed: [], notices: [] });
	expect(api.approveExpenseDraft).toHaveBeenCalledTimes(1);
	expect(api.invalidateMonthLoads).not.toHaveBeenCalled();
	expect(api.fetchPendingExpenseDrafts).not.toHaveBeenCalled();
});
it('invalidates persistent months even on thrown refresh errors and tolerates deletion failure', async () => {
	api.forceRefetchMonthlyExpenses.mockRejectedValueOnce(new Error());
	api.clearExpenseCacheForMonth.mockRejectedValueOnce(new Error());
	expect((await store.batchApproveDrafts(['a', 'b'])).succeeded).toEqual(['a', 'b']);
	expect(api.clearExpenseCacheForMonth).toHaveBeenCalledWith('2025-02');
	expect(get(store.syncError)).toBeTruthy();
	expect(get(store.pendingError)).toBeNull();
	await store.approveDraft('a');
	expect(get(store.syncError)).toBeNull();
});
it('separates pending and history errors and retries', async () => {
	api.fetchProcessedExpenseDrafts.mockRejectedValueOnce(new Error());
	await store.loadProcessedDrafts();
	expect(get(store.pendingError)).toBeNull();
	expect(get(store.processedError)).toBeTruthy();
	api.fetchPendingExpenseDrafts.mockRejectedValueOnce(new Error());
	await store.loadPendingDrafts();
	await store.loadProcessedDrafts();
	expect(get(store.processedError)).toBeNull();
	expect(get(store.pendingError)).toBeTruthy();
	await store.loadPendingDrafts();
	expect(get(store.pendingError)).toBeNull();
});
it('prunes at expiry, skips expired batch items and cancels the timer on reset', async () => {
	vi.useFakeTimers();
	try {
		api.fetchPendingExpenseDrafts.mockResolvedValueOnce([
			row,
			{ ...row, id: 'b', expires_at: new Date(Date.now() + 100).toISOString() }
		]);
		await store.loadPendingDrafts();
		const batch = store.batchRejectDrafts(['a', 'b']);
		vi.advanceTimersByTime(100);
		expect(get(store.pendingCount)).toBe(1);
		expect(vi.getTimerCount()).toBe(1);
		expect((await batch).failed[0].id).toBe('b');
		expect(api.rejectExpenseDraft).toHaveBeenCalledTimes(1);
		api.fetchPendingExpenseDrafts.mockResolvedValueOnce([row]);
		await store.loadPendingDrafts({ force: true });
		store.clearAll();
		expect(vi.getTimerCount()).toBe(0);
	} finally {
		vi.useRealTimers();
	}
});
const edit = {
	note: '茶',
	amount: 5,
	ts: row.ts,
	category_id: 'c',
	payer_email: 'a',
	shares_json: { a: 2, b: 3 },
	scope: 'household' as const,
	currency: 'TWD' as const
};
it.each([
	{ note: '飯' },
	{ amount: 4 },
	{ ts: '2025-02-02' },
	{ category_id: 'd' },
	{ payer_email: 'b' },
	{ shares_json: { a: 3, b: 2 } }
])('reports retained approval for %j', async (difference) => {
	api.approveExpenseDraft.mockResolvedValueOnce({
		...row,
		...edit,
		status: 'approved',
		...difference
	});
	expect(await store.approveDraft('a', edit)).toContain('保留原入帳內容');
});
it('compares instants, unordered shares and trimmed rejection reasons on replay', async () => {
	api.approveExpenseDraft.mockResolvedValueOnce({
		...row,
		...edit,
		status: 'approved',
		ts: '2025-02-01T00:00:00+08:00',
		shares_json: { b: 3, a: 2 }
	});
	expect(await store.approveDraft('a', edit)).toBe('');
	api.rejectExpenseDraft.mockResolvedValue({ ...row, status: 'rejected', reject_reason: '舊' });
	expect(await store.rejectDraft('a', ' 舊 ')).toBe('');
	expect(await store.rejectDraft('a', '新')).toContain('保留原拒絕原因');
});
it('compares direct and batch approvals with the original card and identifies the draft', async () => {
	const original = { ...row, ...edit };
	api.fetchPendingExpenseDrafts.mockResolvedValue([original]);
	api.approveExpenseDraft.mockResolvedValue({ ...original, status: 'approved', amount: 15 });
	await store.loadPendingDrafts();
	expect(await store.approveDraft('a')).toContain('茶：此草稿已由其他操作或成員審核');
	expect((await store.batchApproveDrafts(['a'])).notices[0]).toContain(
		'茶：此草稿已由其他操作或成員審核'
	);
});
