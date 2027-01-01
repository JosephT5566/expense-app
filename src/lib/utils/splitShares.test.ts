import { expect, it } from 'vitest';
import { splitShares } from './splitShares';
it('gives the entire remainder to the first allowed member', () => {
	expect(splitShares(8, ['z', 'a', 'b'])).toEqual({ z: 4, a: 2, b: 2 });
	expect(splitShares(8, [])).toEqual({});
});
it.each([0, -1, NaN, Infinity])('leaves shares untouched for %s', (amount) => {
	expect(splitShares(amount, ['a', 'b'])).toEqual({});
});
