import { authorizationId } from '$lib/oauth/consent';
import type { PageLoad } from './$types';

export const prerender = true;
export const ssr = false;
export const load: PageLoad = ({ url }) => ({ authorizationId: authorizationId(url) });
