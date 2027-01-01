export function splitShares(amount: number, users: string[]): Record<string, number> {
	if (!users.length || !Number.isFinite(amount) || amount <= 0) {
		return {};
	}
	const equal = Math.floor(amount / users.length);
	return Object.fromEntries(
		users.map((email, index) => [
			email,
			index === 0 ? amount - equal * (users.length - 1) : equal
		])
	);
}
