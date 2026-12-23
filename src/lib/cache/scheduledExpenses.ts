import { writable, get } from 'svelte/store';
import { get as idbGet, set as idbSet, del } from 'idb-keyval';
import type { ScheduledExpenseRow } from '$lib/types/expense';
import { SCHEDULED_EXPENSE_CACHE_KEY } from '$lib/utils/cache';

type CacheEntry = { data: ScheduledExpenseRow[]; ts: number };

const mem = writable<CacheEntry | null>(null);
let generation = 0;

export async function getScheduledExpensesFromCache(): Promise<ScheduledExpenseRow[] | null> {
	const hit = get(mem);
	if (hit) {
		return hit.data;
	}

	const start = generation;
	const idbHit = (await idbGet<CacheEntry>(SCHEDULED_EXPENSE_CACHE_KEY)) ?? null;
	if (idbHit && start === generation) {
		mem.set(idbHit);
		return idbHit.data;
	}

	return null;
}

export async function setScheduledExpensesCache(data: ScheduledExpenseRow[]) {
	generation++;
	const entry = { data, ts: Date.now() };
	mem.set(entry);
	await idbSet(SCHEDULED_EXPENSE_CACHE_KEY, entry);
}

export async function clearAllScheduledExpensesCache() {
	generation++;
	mem.set(null);
	await del(SCHEDULED_EXPENSE_CACHE_KEY);
}

export async function persistScheduledExpensePatch(row: ScheduledExpenseRow) {
	const cached = await getScheduledExpensesFromCache();
	if (!cached) {
		return;
	}

	const next = cached.filter((item) => item.id !== row.id);
	if (row.status === 'pending') {
		next.unshift(row);
	}

	await setScheduledExpensesCache(next);
}

export async function persistScheduledExpenseDelete(id: string) {
	const cached = await getScheduledExpensesFromCache();
	if (!cached) {
		return;
	}

	await setScheduledExpensesCache(cached.filter((item) => item.id !== id));
}
