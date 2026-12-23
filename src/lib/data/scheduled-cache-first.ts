import { browser } from '$app/environment';
import { getScheduledExpensesFromCache } from '$lib/cache/scheduledExpenses';
import { listScheduledExpenses } from '$lib/data/scheduled-expenses.fetcher';
import Logger from '$lib/utils/logger';

export async function getPendingScheduledFromCacheFirst(force: boolean, isCurrent: () => boolean) {
	const cached =
		browser && !force
			? await getScheduledExpensesFromCache().catch((error) => {
					Logger.error('Read scheduled expenses cache failed:', error);
					return null;
				})
			: null;
	if (!isCurrent()) {
		return;
	}

	// The store guards both writes and can display a hit before the request completes.
	return { cached, fresh: listScheduledExpenses({ status: 'pending', limit: 500 }) };
}
