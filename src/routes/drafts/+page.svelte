<script lang="ts">
	import { page } from '$app/state';
	import { resolve } from '$app/paths';
	import { onMount } from 'svelte';
	import Icon from '@iconify/svelte/dist/OfflineIcon.svelte';
	import { Button } from '$lib/components/shadcn/button';
	import { allowedUserInfo } from '$lib/stores/appSetting.store';
	import { categoryIconMap, expenseOptions } from '$lib/stores/categories.store';
	import { accountIdentity, user } from '$lib/stores/session.store';
	import {
		pendingDrafts,
		pendingCount,
		processedDrafts,
		loadingPending,
		loadingProcessed,
		pendingError,
		processedError,
		syncError,
		loadProcessedDrafts,
		approveDraft,
		rejectDraft,
		batchApproveDrafts,
		batchRejectDrafts
	} from '$lib/stores/expense-drafts.store';
	import {
		liveTargets,
		scheduleHighlight,
		money,
		source,
		time,
		taiwanDay
	} from '$lib/components/drafts/drafts';
	import ReviewDialog from '$lib/components/drafts/ReviewDialog.svelte';
	import type { ExpenseDraftRow, ApproveDraftExpenseInput } from '$lib/types/expense-draft';

	const history = $derived(page.url.searchParams.get('tab') === 'history');
	let dismissedUrl = $state<URL | null>(null);
	const highlight = $derived(
		page.url === dismissedUrl ? null : page.url.searchParams.get('highlight')
	);
	const listError = $derived(history ? $processedError : $pendingError);
	const rows = $derived(history ? $processedDrafts : $pendingDrafts);
	let selecting = $state(false);
	let selected = $state<string[]>([]);
	const ids = $derived(liveTargets($pendingDrafts, selected));
	let busy = $state(false);
	let message = $state('');
	let dialog = $state<{ draft?: ExpenseDraftRow; id?: string; originalCount: number } | null>(
		null
	);
	const targets = $derived(dialog?.id ? liveTargets($pendingDrafts, [dialog.id]) : ids);
	let generation = 0;
	// Scroll bookkeeping must not retrigger the highlight effect.
	// eslint-disable-next-line svelte/prefer-svelte-reactivity
	const handled = new Set<string>();
	onMount(() => {
		let previous: string | null = null;
		const unsubscribe = user.subscribe((account) => {
			const identity = accountIdentity(account);
			if (identity === previous) {
				return;
			}
			if (previous !== null) {
				dismissedUrl = page.url;
			}
			previous = identity;
			generation++;
			dialog = null;
			selected = [];
			selecting = false;
			busy = false;
			message = '';
			handled.clear();
		});
		return () => {
			generation++;
			unsubscribe();
		};
	});
	const name = (email: string) => $allowedUserInfo[email]?.name ?? email;
	$effect(() => {
		if (history && $user) {
			void loadProcessedDrafts({ force: true });
		}
	});
	$effect(() => {
		const id = highlight;
		if (!history && id && rows.some((d) => d.id === id)) {
			return scheduleHighlight(id, handled, () =>
				document.getElementById('draft-' + id)?.scrollIntoView({ block: 'center' })
			);
		}
	});
	$effect(() => {
		if (history || !$pendingCount) {
			selecting = false;
			selected = [];
		}
	});
	function toggle() {
		selecting = !selecting;
		selected = [];
		message = '';
	}
	async function batch(targets: string[], reject = false, reason?: string) {
		const session = generation;
		busy = true;
		const notes = new Map(rows.map((d) => [d.id, d.note]));
		try {
			const { succeeded, failed, notices } = await (reject
				? batchRejectDrafts(targets, reason)
				: batchApproveDrafts(targets));
			if (session !== generation) {
				return;
			}
			message = [
				'成功 ' + succeeded.length + ' 筆，失敗 ' + failed.length + ' 筆',
				...notices,
				...failed.map((f) => (notes.get(f.id) ?? f.id) + '：' + f.message)
			].join('\n');
			selected = history
				? []
				: liveTargets(
						$pendingDrafts,
						failed.map((f) => f.id)
					);
			selecting = selected.length > 0;
		} finally {
			if (session === generation) {
				busy = false;
			}
		}
	}
	async function submit(expense?: ApproveDraftExpenseInput, reason?: string) {
		if (!dialog) {
			return;
		}
		const current = liveTargets($pendingDrafts, dialog.id ? [dialog.id] : selected);
		if (!current.length) {
			throw new Error('草稿已被審核或已過期。');
		}
		if (!dialog.id) {
			return batch(current, true, reason);
		}
		const session = generation;
		busy = true;
		message = '';
		try {
			const notice = await (expense
				? approveDraft(dialog.id, expense)
				: rejectDraft(dialog.id, reason));
			if (session === generation) {
				message = notice;
			}
		} finally {
			if (session === generation) {
				busy = false;
			}
		}
	}
	async function approve(id: string) {
		const session = generation;
		busy = true;
		message = '';
		try {
			const notice = await approveDraft(id);
			if (session === generation) {
				message = notice;
			}
		} catch (e) {
			if (session === generation) {
				message = (e as Error).message;
			}
		} finally {
			if (session === generation) {
				busy = false;
			}
		}
	}
</script>

<section class:pb-20={selecting && !history} class="md:pb-0 space-y-4 [overflow-wrap:anywhere]">
	<div class="flex items-center justify-between">
		<h2 class="text-xl font-bold">草稿收件夾</h2>
		{#if !history && $pendingCount}<Button variant="outline" disabled={busy} onclick={toggle}
				>{selecting ? '取消選取' : '選取'}</Button
			>{/if}
	</div>
	<p class="text-sm opacity-75">agent 透過 MCP 提出的支出，審核通過後才會入帳。</p>
	<nav class="grid grid-cols-2 rounded-xl bg-muted p-1 text-center text-sm" aria-label="草稿狀態">
		<a
			href={resolve('/drafts')}
			aria-current={!history ? 'page' : undefined}
			class="rounded-lg p-2 aria-[current=page]:bg-background aria-[current=page]:shadow-sm"
			>待審核 ({$pendingCount})</a
		>
		<a
			href={resolve('/drafts?tab=history')}
			aria-current={history ? 'page' : undefined}
			class="rounded-lg p-2 aria-[current=page]:bg-background aria-[current=page]:shadow-sm"
			>已處理</a
		>
	</nav>
	{#if listError}<p role="alert" class="text-[var(--c-error)]">{listError}</p>{/if}
	{#if $syncError}<p role="alert" class="text-[var(--c-error)]">{$syncError}</p>{/if}
	{#if message}<p role="status" class="card whitespace-pre-line p-3 text-sm">{message}</p>{/if}
	{#if selecting && !history && $pendingCount}
		<Button
			variant="outline"
			disabled={busy}
			onclick={() => (selected = ids.length === $pendingCount ? [] : rows.map((d) => d.id))}
			>{ids.length === $pendingCount ? '取消全選' : '全選'}</Button
		>
	{/if}
	{#each rows as d (d.id)}
		<article
			id={'draft-' + d.id}
			class="card space-y-3 p-4 text-sm"
			class:draft-highlight={!history && highlight === d.id}
		>
			<div class="flex items-center gap-2">
				{#if selecting && !history}<input
						type="checkbox"
						class="size-5"
						disabled={busy}
						aria-label={'選取 ' + d.note}
						value={d.id}
						bind:group={selected}
					/>{/if}
				<Icon icon={$categoryIconMap[d.category_id] ?? 'ph:tag-duotone'} width={24} />
				{$expenseOptions.find((c) => c.value === d.category_id)?.label ?? '未知分類'}
				<span class="rounded bg-muted px-2 py-0.5 text-xs"
					><span aria-hidden="true">{d.scope === 'household' ? 'H' : 'P'}</span><span
						class="sr-only">{d.scope === 'household' ? '家庭支出' : '個人支出'}</span
					></span
				>
				{#if history}<strong class="draft-badge"
						>{d.status === 'approved' ? '已通過' : '已拒絕'}</strong
					>{/if}
			</div>
			<div class="flex justify-between gap-2 text-lg font-semibold">
				<h3>{d.note}</h3>
				<span class="shrink-0 tabular-nums">{money(d.amount)}</span>
			</div>
			<p>{taiwanDay(d.ts)} · {name(d.payer_email)} 付款</p>
			<p>
				{d.scope === 'personal'
					? '個人支出'
					: Object.entries(d.shares_json)
							.map(([email, n]) => name(email) + ' ' + money(n))
							.join(' · ')}
			</p>
			<p class="text-xs opacity-70">{source(d, $allowedUserInfo)}</p>
			{#if history}
				<p>
					審核：{d.reviewed_by_email ? name(d.reviewed_by_email) : '—'} · {time(
						d.reviewed_at ?? d.updated_at
					)}
				</p>
				{#if d.reject_reason}<p>拒絕原因：{d.reject_reason}</p>{/if}
			{:else}
				{#if d.possible_duplicate}<p class="draft-badge">
						可能重複：近期已有相似的支出或草稿，請確認後再通過
					</p>{/if}
				{#if !selecting}
					<div class="grid grid-cols-[1fr_auto_1fr] gap-2 border-t pt-3">
						<Button disabled={busy} onclick={() => approve(d.id)}>通過</Button>
						<Button
							disabled={busy}
							variant="outline"
							onclick={() => (dialog = { draft: d, id: d.id, originalCount: 1 })}
							>修改後通過</Button
						>
						<Button
							disabled={busy}
							variant="destructive"
							onclick={() => (dialog = { id: d.id, originalCount: 1 })}>拒絕</Button
						>
					</div>
				{/if}
			{/if}
		</article>
	{:else}
		{#if history ? $loadingProcessed : $loadingPending}<p>載入中…</p>{:else if !listError}<p
				class="card p-8 text-center opacity-75"
			>
				{history ? '目前沒有已處理紀錄' : '目前沒有待審核草稿'}
			</p>{/if}
	{/each}
	{#if selecting && !history && $pendingCount}
		<div
			class="fixed inset-x-4 bottom-[var(--nav-height)] z-10 border border-[var(--c-text)] md:sticky md:bottom-0 grid grid-cols-2 gap-2 rounded-xl bg-[var(--c-card)] p-3 shadow-lg"
		>
			<Button disabled={busy || !ids.length} onclick={() => batch(ids)}
				>批次通過 ({ids.length})</Button
			>
			<Button
				variant="destructive"
				disabled={busy || !ids.length}
				onclick={() => (dialog = { originalCount: ids.length })}
				>批次拒絕 ({ids.length})</Button
			>
		</div>
	{/if}
</section>
{#if dialog}<ReviewDialog
		draft={dialog.draft}
		count={targets.length}
		originalCount={dialog.originalCount}
		{submit}
		close={() => (dialog = null)}
	/>{/if}
