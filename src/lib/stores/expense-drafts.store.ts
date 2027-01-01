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
import { clearExpenseCacheForMonth } from '$lib/cache/monthlyExpense';
import {
	invalidateMonthLoads,
	markMonthLoaded,
	markMonthNeedsRevalidation
} from './expenses.store';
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
		if (loaded && !force && !get(failure)) {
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
const unexpired = (rows: ExpenseDraftRow[]) =>
	rows.filter((row) => Date.parse(row.expires_at) > Date.now());
const pending = draftList(async () => unexpired(await fetchPendingExpenseDrafts()));
let expiryTimer: ReturnType<typeof setTimeout> | undefined;
pending.rows.subscribe((rows) => {
	clearTimeout(expiryTimer);
	if (!rows.length) {
		return;
	}
	const next = Math.min(...rows.map((row) => Date.parse(row.expires_at)));
	expiryTimer = setTimeout(
		() => pending.rows.update(unexpired),
		Math.min(next - Date.now(), 2147483647)
	);
});
const processed = draftList(fetchProcessedExpenseDrafts);
export const { rows: pendingDrafts, loading: loadingPending, load: loadPendingDrafts } = pending;
export const {
	rows: processedDrafts,
	loading: loadingProcessed,
	load: loadProcessedDrafts
} = processed;
export const pendingCount = derived(pendingDrafts, (rows) => rows.length);
export const syncError = writable<string | null>(null);
export const pendingError = pending.failure;
export const processedError = processed.failure;

function replayNotice(
	row: ExpenseDraftRow,
	expense?: ApproveDraftExpenseInput,
	reason?: string | null
) {
	const prefix = '此草稿已由其他操作或成員審核，';
	if (row.status === 'rejected' && (row.reject_reason ?? null) !== (reason?.trim() || null)) {
		return prefix + '已保留原拒絕原因，本次原因未套用。';
	}
	if (
		row.status === 'approved' &&
		expense &&
		(row.scope !== expense.scope ||
			row.currency !== expense.currency ||
			row.note !== expense.note ||
			row.amount !== expense.amount ||
			Date.parse(row.ts) !== Date.parse(expense.ts) ||
			row.category_id !== expense.category_id ||
			row.payer_email !== expense.payer_email ||
			Object.keys(row.shares_json).length !== Object.keys(expense.shares_json).length ||
			Object.entries(expense.shares_json).some(([email, n]) => row.shares_json[email] !== n))
	) {
		return prefix + '已保留原入帳內容，入帳內容與本次審核不同。';
	}
	return '';
}

async function review(
	ids: string[],
	action: (id: string) => Promise<ExpenseDraftRow>,
	expense?: ApproveDraftExpenseInput,
	reason?: string | null
) {
	const notices: string[] = [];
	const originals = new Map(get(pendingDrafts).map((d) => [d.id, d]));
	const session = generation;
	const succeeded: string[] = [];
	const failed: { id: string; message: string }[] = [];
	const months = new Set<string>();
	for (const id of new Set(ids)) {
		if (session !== generation) {
			break;
		}
		try {
			const original = originals.get(id);
			if (original && Date.parse(original.expires_at) <= Date.now()) {
				failed.push({ id, message: '草稿已過期，無法審核。' });
				continue;
			}
			const row = await action(id);
			if (session !== generation) {
				break;
			}
			const notice = replayNotice(row, expense ?? original, reason);
			if (notice) {
				notices.push((original?.note ?? row.note ?? id) + '：' + notice);
			}
			succeeded.push(id);
			if (row.status === 'approved') {
				const month = getTaiwanMonthKey(row.ts);
				invalidateMonthLoads(month);
				months.add(month);
			}
		} catch (e) {
			if (session !== generation) {
				break;
			}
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
	return session === generation
		? { succeeded, failed, notices }
		: { succeeded: [], failed: [], notices: [] };
}
async function refreshExpenses(months: Set<string>, session: number) {
	const current = () => generation === session;
	syncError.set(null);
	const results = await Promise.allSettled([
		clearMonthlyBalancesCache(),
		...[...months].map(async (month) => {
			try {
				if (!(await forceRefetchMonthlyExpenses(month, 0, current))) {
					throw new Error('Month refresh failed');
				}
				if (current()) {
					markMonthLoaded(month);
				}
			} catch (error) {
				if (!current()) {
					return;
				}
				markMonthNeedsRevalidation(month);
				await clearExpenseCacheForMonth(month);
				throw error;
			}
		})
	]);
	if (current() && results.some((r) => r.status === 'rejected')) {
		syncError.set('已入帳，但支出同步失敗，請重新整理。');
	}
}
export const batchApproveDrafts = (ids: string[]) => review(ids, (id) => approveExpenseDraft(id));
export const batchRejectDrafts = (ids: string[], reason?: string | null) =>
	review(ids, (id) => rejectExpenseDraft(id, reason), undefined, reason);
async function single(result: ReturnType<typeof review>) {
	const { failed, notices } = await result;
	if (failed.length) {
		throw new Error(failed[0].message);
	}
	return notices[0] ?? '';
}
export const approveDraft = (id: string, expense?: ApproveDraftExpenseInput) =>
	single(review([id], (id) => approveExpenseDraft(id, expense), expense));
export const rejectDraft = (id: string, reason?: string | null) =>
	single(batchRejectDrafts([id], reason));
export function clearAll() {
	generation++;
	pending.reset();
	processed.reset();
	syncError.set(null);
}
