import { beforeEach, expect, it, vi } from 'vitest';
import { get } from 'svelte/store';
import type { ScheduledExpenseRow } from '$lib/types/expense';
import * as store from './scheduled-expenses.store';
import {
	clearAllScheduledExpensesCache,
	setScheduledExpensesCache
} from '$lib/cache/scheduledExpenses';
import Logger from '$lib/utils/logger';

const api = vi.hoisted(() => ({ listScheduledExpenses: vi.fn(), cancelScheduledExpense: vi.fn() }));
const idb = vi.hoisted(() => ({ get: vi.fn(), set: vi.fn(), del: vi.fn() }));
vi.mock('$lib/data/scheduled-expenses.fetcher', () => api);
vi.mock('$lib/stores/expenses.store', () => ({}));
vi.mock('$app/environment', () => ({ browser: true }));
vi.mock('idb-keyval', () => idb);
vi.mock('$lib/utils/logger', () => ({ default: { error: vi.fn() } }));

const row = {
	id: 'one',
	status: 'pending',
	scheduled_for: '2026-09-30T00:00:00Z'
} as ScheduledExpenseRow;

beforeEach(async () => {
	store.clearAll();
	await clearAllScheduledExpensesCache();
	vi.resetAllMocks();
});

async function startCachedLoad() {
	await setScheduledExpensesCache([row]);
	idb.set.mockClear();
	let resolve!: (result: { items: ScheduledExpenseRow[] }) => void;
	const request = new Promise((done) => {
		resolve = done;
	});
	api.listScheduledExpenses.mockReturnValueOnce(request);
	await store.loadPending();
	expect(get(store.items)).toEqual([row]);
	expect(get(store.loading)).toBe(false);
	expect(api.listScheduledExpenses).toHaveBeenCalledTimes(1);
	return resolve;
}

it('immediately shows a fresh cache hit and removes remotely completed rows on revalidation', async () => {
	const resolve = await startCachedLoad();
	resolve({ items: [] });
	await vi.waitFor(() => expect(get(store.items)).toEqual([]));
	expect(idb.set).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ data: [] }));
});

it('discards a revalidation after local cancellation in both store and cache', async () => {
	const resolve = await startCachedLoad();
	api.cancelScheduledExpense.mockResolvedValueOnce({ ...row, status: 'cancelled' });
	await store.cancel(row.id);
	expect(idb.set).toHaveBeenCalledTimes(1);
	resolve({ items: [row] });
	await new Promise((done) => setTimeout(done, 0));
	expect(get(store.items)).toEqual([]);
	expect(idb.set).toHaveBeenCalledTimes(1);
});

it('ignores a foreground response after sign-out', async () => {
	let resolve!: (result: { items: ScheduledExpenseRow[] }) => void;
	api.listScheduledExpenses.mockReturnValueOnce(
		new Promise((done) => {
			resolve = done;
		})
	);
	const load = store.loadPending({ force: true });
	store.clearAll();
	resolve({ items: [row] });
	await load;
	expect(get(store.loaded)).toBe(false);
	expect(get(store.items)).toEqual([]);
	expect(idb.set).not.toHaveBeenCalled();
});

it('forces a reload of loaded rows and deduplicates overlapping requests', async () => {
	store.setPendingItems([row]);
	api.listScheduledExpenses.mockResolvedValueOnce({ items: [] });
	await Promise.all([store.loadPending({ force: true }), store.loadPending({ force: true })]);
	expect(api.listScheduledExpenses).toHaveBeenCalledTimes(1);
	expect(get(store.items)).toEqual([]);
});

it('keeps cached rows when background revalidation fails', async () => {
	await setScheduledExpensesCache([row]);
	api.listScheduledExpenses.mockRejectedValueOnce(new Error('offline'));
	await store.loadPending();
	await vi.waitFor(() => expect(Logger.error).toHaveBeenCalled());
	expect(get(store.items)).toEqual([row]);
	expect(idb.set).toHaveBeenCalledTimes(1);
});
