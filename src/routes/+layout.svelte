<script lang="ts">
	import {
		loadPendingDrafts,
		clearAll as clearAllExpenseDrafts
	} from '$lib/stores/expense-drafts.store';
	import { isConsentRoute, listenForExpenses } from '$lib/oauth/route';
	import '../app.css';
	import '$lib/icons/register';
	import { pwaInfo } from 'virtual:pwa-info';
	import { page } from '$app/state';
	import { untrack, onMount } from 'svelte';
	import { type LayoutData } from './$types';
	import type { Snippet } from 'svelte';
	// eslint-disable-next-line @typescript-eslint/no-unused-vars
	import { afterNavigate, goto, invalidateAll } from '$app/navigation';
	import { resolve } from '$app/paths';
	import type { AppUser } from '$lib/types/user';

	import {
		accountIdentity,
		setFromLoad as setSessionStore,
		user as currentUser
	} from '$lib/stores/session.store';
	import { setFromLoad as setCategoriesStore } from '$lib/stores/categories.store';
	import { setFromLoad as setAppSettingStore } from '$lib/stores/appSetting.store';
	import {
		items as expenseItems,
		clearAll as clearAllExpenses
	} from '$lib/stores/expenses.store';
	import {
		loadPending as loadPendingScheduledExpenses,
		clearAll as clearAllScheduledExpenses
	} from '$lib/stores/scheduled-expenses.store';
	import '$lib/theme.css';
	import Header from '$lib/components/ui/Header.svelte';
	import BottomNav from '$lib/components/ui/BottomNav.svelte';
	import AuthModal from '$lib/components/ui/AuthModal.svelte';
	import { isDev } from '$lib/utils/helpers';
	import { startAuthListener } from '$lib/supabase/auth';
	import { clearAllExpensesCache } from '$lib/cache/monthlyExpense';
	import { clearMonthlyBalancesCache } from '$lib/cache/monthlyBalances';
	import { clearAllScheduledExpensesCache } from '$lib/cache/scheduledExpenses';
	import { ensureMonthLoaded } from '$lib/data/month-loader';
	import Logger from '$lib/utils/logger';
	import SideNav from '$lib/components/ui/SideNav.svelte';
	import classNames from 'classnames';

	let mainEl: HTMLElement | undefined;

	afterNavigate(({ type, to }) => {
		if (
			type !== 'enter' &&
			$currentUser?.email &&
			(to?.route.id === '/' || to?.route.id === '/scheduled')
		) {
			void loadPendingScheduledExpenses({ force: true });
		}
		if (
			type !== 'enter' &&
			$currentUser?.email &&
			['/', '/setting', '/drafts'].includes(to?.route.id ?? '')
		) {
			void loadPendingDrafts({ force: true });
		}
		if (type !== 'popstate') {
			mainEl?.scrollTo({ top: 0 });
		}
	});

	const webManifestLink = $derived(pwaInfo ? pwaInfo.webManifest.linkTag : '');

	let {
		data,
		children
	}: {
		children: Snippet;
		data: LayoutData;
	} = $props();
	const consent = $derived(isConsentRoute(page.route.id));
	function initialize(data: LayoutData) {
		const { user, categories, allowedEmails, month } = data ?? {};

		// 1) 直接 set，不要在 component 內再發請求
		setSessionStore(user as AppUser | null);
		if (categories) {
			setCategoriesStore(categories);
		}
		if (allowedEmails) {
			setAppSettingStore(allowedEmails);
		}

		// Try to fetch expenses after the user value is set successfully.
		if (month) {
			// Merges into the store (keeping neighbouring months that may have finished loading
			// first) and marks the month as fully loaded.
			ensureMonthLoaded(month).then(() => {
				Logger.log('User signed in, the first time we fetch month data for:', month);
			});
		}
	}
	let wasConsent = untrack(() => consent);
	if (!wasConsent) {
		untrack(() => initialize(data));
	} else {
		setSessionStore(null);
	}

	onMount(() => {
		const splash = document.getElementById('app-splash');
		if (splash) {
			splash.dataset.leaving = 'true';
			splash.addEventListener('transitionend', () => splash.remove(), { once: true });
			window.setTimeout(() => splash.remove(), 250);
		}

		return startAuthListener();
	});

	$effect(() => {
		if (consent) {
			wasConsent = true;
		} else if (wasConsent) {
			untrack(() => initialize(data));
			wasConsent = false;
		}
		return listenForExpenses(consent, () => untrack(startExpenseListeners));
	});
	function startExpenseListeners() {
		const unsubExpenseStore = isDev
			? expenseItems.subscribe(($items) => {
					Logger.log('Expenses items changed:', $items);
				})
			: null;

		let activeIdentity: string | null = null;
		let lastRefresh = 0;
		function refreshOnReturn() {
			if (
				!activeIdentity ||
				document.visibilityState !== 'visible' ||
				Date.now() - lastRefresh < 1000
			) {
				return;
			}
			lastRefresh = Date.now();
			void loadPendingDrafts({ force: true });
			void loadPendingScheduledExpenses({ force: true });
		}
		document.addEventListener('visibilitychange', refreshOnReturn);
		window.addEventListener('focus', refreshOnReturn);

		const unsubUser = currentUser.subscribe(($user) => {
			const identity = accountIdentity($user);
			if (!$user || activeIdentity !== identity) {
				if (!$user || activeIdentity) {
					clearAllExpenseDrafts();
					clearAllScheduledExpenses();
					void clearAllScheduledExpensesCache();
				}
				activeIdentity = identity;
				lastRefresh = Date.now();
				if (activeIdentity) {
					void loadPendingDrafts();
					void loadPendingScheduledExpenses();
				}
			}
			Logger.log('User changed:', $user?.email);
			if (!$user) {
				// callback logout handler
				clearAllExpenses();
				clearAllExpensesCache();
				void clearMonthlyBalancesCache();
				goto(resolve('/'));
			} else {
				// User sign in. Trigger load in the layout.ts to refetch data
				// invalidateAll();
			}
		});

		return () => {
			document.removeEventListener('visibilitychange', refreshOnReturn);
			window.removeEventListener('focus', refreshOnReturn);
			unsubExpenseStore?.();

			unsubUser?.();
		};
	}
</script>

<svelte:head>
	<title>JoPie</title>
	<!-- eslint-disable-next-line svelte/no-at-html-tags -->
	{@html webManifestLink}
</svelte:head>

<div class="flex h-dvh min-h-0 flex-col">
	<div class="shrink-0"><Header appName="JoPie" /></div>
	<div class="flex min-h-0 flex-1">
		{#if !consent}<SideNav />{/if}
		<main
			bind:this={mainEl}
			class={classNames(
				'p-4 space-y-3 w-full flex-1 min-h-0 pb-[calc(var(--nav-height)+8px)] overflow-auto',
				'md:pb-4 md:max-w-screen-md md:mx-auto'
			)}
		>
			{@render children?.()}
		</main>
		{#if !consent}<BottomNav />{/if}
	</div>
</div>
{#if !consent}<AuthModal />{/if}
