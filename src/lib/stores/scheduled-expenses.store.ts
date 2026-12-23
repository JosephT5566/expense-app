import { derived, get, readable, writable } from 'svelte/store';
import {
	cancelScheduledExpense,
	confirmScheduledExpense,
	deleteScheduledExpense,
	type UpsertScheduledExpenseInput,
	upsertScheduledExpense
} from '$lib/data/scheduled-expenses.fetcher';
import { getPendingScheduledFromCacheFirst } from '$lib/data/scheduled-cache-first';
import {
	setScheduledExpensesCache,
	persistScheduledExpenseDelete,
	persistScheduledExpensePatch
} from '$lib/cache/scheduledExpenses';
import type { ScheduledExpenseRow } from '$lib/types/expense';
import * as expensesStore from '$lib/stores/expenses.store';
import Logger from '$lib/utils/logger';

export const items = writable<ScheduledExpenseRow[]>([]);
export const loading = writable(false);
export const error = writable<unknown>(null);
export const loaded = writable(false);
const nowISO = readable(new Date().toISOString(), (set) => {
	const timer = setInterval(() => set(new Date().toISOString()), 60 * 1000);
	return () => clearInterval(timer);
});

export const dueItems = derived([items, nowISO], ([$items, $nowISO]) => {
	return $items
		.filter((row) => row.status === 'pending' && row.scheduled_for <= $nowISO)
		.sort((a, b) => a.scheduled_for.localeCompare(b.scheduled_for));
});

export function setPendingItems(rows: ScheduledExpenseRow[]) {
	items.set(sortPending(rows));
	loaded.set(true);
}

let revision = 0;
let inFlight: number | undefined;

export async function loadPending({ force = false } = {}) {
	return loadAttempt(force, 1);
}

async function loadAttempt(force: boolean, attempt: number): Promise<void> {
	if (inFlight === revision || (!force && get(loaded))) {
		return;
	}

	const start = revision;
	const isCurrent = () => start === revision;
	inFlight = start;
	loading.set(!get(loaded));
	error.set(null);

	function failed(errorValue: unknown) {
		if (!isCurrent()) {
			return;
		}
		if (!get(loaded)) {
			error.set(errorValue);
		}
		Logger.error('Load scheduled expenses failed:', errorValue);
	}

	function finish() {
		// clearAll and newer loads relinquish this request's ownership. Only local
		// mutations change the revision while leaving this request in flight.
		if (inFlight === start) {
			if (!isCurrent() && attempt < 3) {
				return loadAttempt(true, attempt + 1);
			}
			inFlight = undefined;
			loading.set(false);
		}
	}

	try {
		const result = await getPendingScheduledFromCacheFirst(force, isCurrent);
		if (!result) {
			return finish();
		}
		const { cached, fresh } = result;
		if (cached && isCurrent()) {
			setPendingItems(cached);
			loading.set(false);
		}
		const refresh = fresh
			.then(({ items }) => {
				if (!isCurrent()) {
					return;
				}
				setPendingItems(items);
				return setScheduledExpensesCache(items);
			})
			.catch(failed)
			.finally(finish);
		if (!cached) {
			await refresh;
		}
	} catch (e) {
		failed(e);
		return finish();
	}
}

export async function save(input: UpsertScheduledExpenseInput) {
	const row = await upsertScheduledExpense(input);
	upsertLocal(row);
	await persistScheduledExpensePatch(row);
	return row;
}

export async function remove(id: string) {
	const { status } = await deleteScheduledExpense(id);
	if (status !== 204) {
		throw new Error(`Failed to delete scheduled expense, status code: ${status}`);
	}

	removeLocal(id);
	await persistScheduledExpenseDelete(id);
}

export async function cancel(id: string) {
	const row = await cancelScheduledExpense(id);

	if (row.status === 'pending') {
		upsertLocal(row);
	} else {
		removeLocal(id);
	}

	await persistScheduledExpensePatch(row);
	return row;
}

export async function approve(id: string) {
	const result = await confirmScheduledExpense(id);
	expensesStore.upsertOne(result.expense);

	if (result.scheduledExpense.status === 'pending') {
		upsertLocal(result.scheduledExpense);
		await persistScheduledExpensePatch(result.scheduledExpense);
	} else {
		removeLocal(id);
		await persistScheduledExpenseDelete(id);
	}

	return result;
}

export function clearAll() {
	revision++;
	inFlight = undefined;
	loading.set(false);
	items.set([]);
	error.set(null);
	loaded.set(false);
}

function upsertLocal(row: ScheduledExpenseRow) {
	revision++;
	items.update((prev) => sortPending([row, ...prev.filter((item) => item.id !== row.id)]));
}

function removeLocal(id: string) {
	revision++;
	items.update((prev) => prev.filter((row) => row.id !== id));
}

function sortPending(rows: ScheduledExpenseRow[]) {
	return rows
		.filter((row) => row.status === 'pending')
		.sort((a, b) => a.scheduled_for.localeCompare(b.scheduled_for));
}
