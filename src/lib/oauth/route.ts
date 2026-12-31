// SvelteKit route IDs omit the deployment base and query string.
export function isConsentRoute(routeId: string | null) {
	return routeId === '/oauth/consent';
}

export function listenForExpenses(consent: boolean, start: () => () => void) {
	if (!consent) {
		return start();
	}
}
