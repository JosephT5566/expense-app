import { derived, get, writable } from 'svelte/store';
import {
	approveExpenseDraft,
	rejectExpenseDraft,
	fetchPendingExpenseDrafts,
	fetchProcessedExpenseDrafts,
	formatDraftRpcError
} from '$lib/data/expense-drafts.fetcher';
import { forceRefetchMonthlyExpenses } from '$lib/data/expenses.fetcher';
import { clearMonthlyBalancesCache } from '$lib/cache/monthlyBalances';
import { markMonthNeedsRevalidation } from './expenses.store';
import { getTaiwanMonthKey } from '$lib/utils/dates';
import type { ApproveDraftExpenseInput, ExpenseDraftRow } from '$lib/types/expense-draft';

let generation = 0;
function draftList(fetchRows: () => Promise<ExpenseDraftRow[]>) {
	const rows = writable<ExpenseDraftRow[]>([]);
	const loading = writable(false);
	const failure = writable<string | null>(null);
	let request: Promise<void> | undefined;
	let loaded = false;
	let revision = 0;
	function load({ force = false } = {}) {
		if (request) {
			return request;
		}
		if (loaded && !force) {
			return Promise.resolve();
		}
		const version = ++revision;
		loading.set(true);
		failure.set(null);
		request = fetchRows()
			.then((result) => {
				if (version !== revision) {
					return;
				}
				rows.set(result);
				loaded = true;
			})
			.catch(() => {
				if (version === revision) {
					failure.set('草稿載入失敗，請稍後再試。');
				}
			})
			.finally(() => {
				if (version === revision) {
					loading.set(false);
					request = undefined;
				}
			});
		return request;
	}
	function refresh() {
		// A pre-review query can still contain the rows just processed.
		request = undefined;
		return load({ force: true });
	}
	function reset() {
		revision++;
		request = undefined;
		loaded = false;
		loading.set(false);
		rows.set([]);
		failure.set(null);
	}
	return {
		rows,
		loading,
		failure,
		load,
		refresh,
		reset,
		requested: () => loaded || !!request || !!get(failure)
	};
}
const pending = draftList(async () =>
	(await fetchPendingExpenseDrafts()).filter((d) => Date.parse(d.expires_at) > Date.now())
);
const processed = draftList(fetchProcessedExpenseDrafts);
export const { rows: pendingDrafts, loading: loadingPending, load: loadPendingDrafts } = pending;
export const {
	rows: processedDrafts,
	loading: loadingProcessed,
	load: loadProcessedDrafts
} = processed;
export const pendingCount = derived(pendingDrafts, (rows) => rows.length);
const syncError = writable<string | null>(null);
export const error = derived(
	[pending.failure, processed.failure, syncError],
	(errors) => errors.find(Boolean) ?? null
);

async function review(ids: string[], action: (id: string) => Promise<ExpenseDraftRow>) {
	const session = generation;
	const succeeded: string[] = [];
	const failed: { id: string; message: string }[] = [];
	const months = new Set<string>();
	for (const id of new Set(ids)) {
		if (session !== generation) {
			break;
		}
		try {
			const row = await action(id);
			succeeded.push(id);
			if (row.status === 'approved') {
				months.add(getTaiwanMonthKey(row.ts));
			}
		} catch (e) {
			failed.push({ id, message: formatDraftRpcError(e) });
		}
	}
	if (session === generation) {
		pendingDrafts.update((rows) => rows.filter((row) => !succeeded.includes(row.id)));
		await Promise.all([
			pending.refresh(),
			processed.requested() ? processed.refresh() : undefined,
			months.size ? refreshExpenses(months, session) : undefined
		]);
	}
	return { succeeded, failed };
}
async function refreshExpenses(months: Set<string>, session: number) {
	const current = () => generation === session;
	syncError.set(null);
	const results = await Promise.allSettled([
		clearMonthlyBalancesCache(),
		...[...months].map(async (month) => {
			if (!(await forceRefetchMonthlyExpenses(month, 0, current)) && current()) {
				markMonthNeedsRevalidation(month);
				throw new Error('Month refresh failed');
			}
		})
	]);
	if (current() && results.some((r) => r.status === 'rejected')) {
		syncError.set('已入帳，但支出同步失敗，請重新整理。');
	}
}
export const batchApproveDrafts = (ids: string[]) => review(ids, (id) => approveExpenseDraft(id));
export const batchRejectDrafts = (ids: string[], reason?: string | null) =>
	review(ids, (id) => rejectExpenseDraft(id, reason));
async function single(id: string, action: (id: string) => Promise<ExpenseDraftRow>) {
	const { failed } = await review([id], action);
	if (failed.length) {
		throw new Error(failed[0].message);
	}
}
export const approveDraft = (id: string, expense?: ApproveDraftExpenseInput) =>
	single(id, (id) => approveExpenseDraft(id, expense));
export const rejectDraft = (id: string, reason?: string | null) =>
	single(id, (id) => rejectExpenseDraft(id, reason));
export function clearAll() {
	generation++;
	pending.reset();
	processed.reset();
	syncError.set(null);
}
