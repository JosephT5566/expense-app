<script lang="ts">
	import Icon from '@iconify/svelte/dist/OfflineIcon.svelte';
	import { resolve } from '$app/paths';
	import { allowedUserInfo } from '$lib/stores/appSetting.store';
	import { categoryIconMap } from '$lib/stores/categories.store';
	import {
		pendingCount,
		pendingDrafts,
		loadingPending,
		loadPendingDrafts,
		pendingError
	} from '$lib/stores/expense-drafts.store';
	import DraftBadge from './DraftBadge.svelte';
	import { money, source } from './drafts';
	let open = $state(false);
	let root: HTMLDivElement;
	let trigger: HTMLButtonElement;
	function close() {
		open = false;
		trigger.focus();
	}
</script>

<svelte:window
	onclick={(e) => {
		if (open && !root.contains(e.target as Node)) {
			open = false;
		}
	}}
	onkeydown={(e) => {
		if (open && e.key === 'Escape') {
			close();
		}
	}}
/>
<div
	role="group"
	onfocusout={(event) => {
		if (!root.contains(event.relatedTarget as Node | null)) {
			open = false;
		}
	}}
	bind:this={root}
	class="md:relative"
>
	<button
		bind:this={trigger}
		type="button"
		aria-controls={open ? 'draft-notifications' : undefined}
		aria-label={$pendingCount ? '通知，' + $pendingCount + ' 筆草稿待審核' : '通知'}
		aria-expanded={open}
		class="relative grid size-9 place-items-center"
		onclick={() => {
			open = !open;
			if (open) {
				void loadPendingDrafts({ force: true });
			}
		}}
	>
		<Icon icon="ph:bell-duotone" width={25} /><span class="absolute -top-1 -right-2"
			><DraftBadge /></span
		>
	</button>
	{#if open}
		<section
			id="draft-notifications"
			aria-label="草稿通知"
			class="absolute top-full right-3 mt-1 w-[min(23rem,calc(100vw-1.5rem))] max-h-[75dvh] overflow-auto rounded-2xl border bg-[var(--c-card)] shadow-xl md:right-0"
		>
			<header class="flex items-center gap-3 p-4">
				<strong>通知</strong><span class="text-sm opacity-75"
					>{$pendingCount} 筆草稿待審核</span
				><button type="button" aria-label="關閉通知" class="ml-auto p-1" onclick={close}
					><Icon icon="ph:x-duotone" width={20} /></button
				>
			</header>
			{#if $pendingError}<p role="alert" class="px-4 text-[var(--c-error)]">
					{$pendingError}
				</p>{/if}
			{#each $pendingDrafts.slice(0, 3) as d (d.id)}
				<a
					href={resolve(`/drafts?highlight=${encodeURIComponent(d.id)}`)}
					onclick={() => (open = false)}
					class="flex gap-3 border-t p-4 hover:bg-muted"
				>
					<Icon
						icon={$categoryIconMap[d.category_id] ?? 'ph:tag-duotone'}
						width={24}
						class="shrink-0"
					/>
					<div class="min-w-0 flex-1">
						<div class="flex justify-between gap-2 font-medium">
							<span class="truncate">{d.note}</span><span
								class="shrink-0 whitespace-nowrap tabular-nums"
								>{money(d.amount)}</span
							>
						</div>
						<p class="mt-1 text-xs opacity-75 [overflow-wrap:anywhere]">
							{source(d, $allowedUserInfo, true)}
						</p>
						{#if d.possible_duplicate}<span
								class="mt-1 inline-block text-xs draft-badge">可能重複</span
							>{/if}
					</div>
				</a>
			{:else}
				{#if $loadingPending}<p class="p-4 text-center">
						載入中…
					</p>{:else if !$pendingError}<p class="p-4 text-center">
						目前沒有待審核草稿
					</p>{/if}
			{/each}
			<a
				class="block border-t p-3 text-center font-medium text-primary"
				href={resolve($pendingCount ? '/drafts' : '/drafts?tab=history')}
				onclick={() => (open = false)}
				>{$pendingCount ? '查看全部 (' + $pendingCount + ')' : '查看已處理紀錄'}</a
			>
		</section>
	{/if}
</div>
