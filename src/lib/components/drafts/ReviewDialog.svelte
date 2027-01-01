<script lang="ts">
	import ExpenseDrawerContent from '../ExpenseDrawerContent.svelte';
	import * as Dialog from '$lib/components/shadcn/dialog';
	import { Button } from '$lib/components/shadcn/button';
	import { allowedUsers } from '$lib/stores/appSetting.store';
	import { expenseOptions } from '$lib/stores/categories.store';
	import { accountIdentity, user } from '$lib/stores/session.store';
	import type { ExpenseDraftRow, ApproveDraftExpenseInput } from '$lib/types/expense-draft';
	import { editPayload, taiwanDay } from './drafts';
	import { onDestroy, untrack } from 'svelte';
	let {
		draft,
		count,
		originalCount,
		submit,
		close
	}: {
		draft?: ExpenseDraftRow;
		count: number;
		originalCount: number;
		submit: (expense?: ApproveDraftExpenseInput, reason?: string) => Promise<void>;
		close: () => void;
	} = $props();
	const owner = untrack(() => accountIdentity($user));
	let active = true;
	const current = () => active && accountIdentity($user) === owner;
	onDestroy(() => {
		active = false;
	});
	let open = $state(true);
	let reason = $state('');
	let busy = $state(false);
	let message = $state('');
	async function save(
		fields?: Omit<ApproveDraftExpenseInput, 'currency' | 'ts' | 'scope'> & { day: string }
	) {
		if (!current() || busy || !count) {
			return;
		}
		busy = true;
		try {
			message = '';
			const expense =
				draft && fields
					? editPayload(
							{ ...fields, scope: draft.scope },
							$user?.email ?? '',
							$allowedUsers,
							$expenseOptions.map((c) => c.value)
						)
					: undefined;
			await submit(expense, reason);
			if (current()) {
				close();
			}
		} catch (e) {
			if (current()) {
				message = (e as Error).message;
			}
		} finally {
			if (current()) {
				busy = false;
			}
		}
	}
</script>

<Dialog.Root
	bind:open
	onOpenChange={(next) => {
		if (!next && busy) {
			open = true;
		} else if (!next) {
			close();
		}
	}}
>
	<Dialog.Content
		showCloseButton={!busy}
		escapeKeydownBehavior={busy ? 'ignore' : 'close'}
		interactOutsideBehavior={busy ? 'ignore' : 'close'}
		class="max-h-[85dvh] overflow-y-auto sm:max-w-md"
	>
		<Dialog.Header
			><Dialog.Title>{draft ? '修改草稿' : '拒絕 ' + count + ' 筆草稿？'}</Dialog.Title>
			<Dialog.Description
				>{draft
					? (draft.scope === 'personal' ? '個人' : '家庭') +
						'支出 · 審核時不可變更個人／家庭類型'
					: '拒絕後無法再通過入帳。'}</Dialog.Description
			></Dialog.Header
		>
		{#if !busy && count < originalCount}<p role="alert">
				部分草稿已由其他成員審核或已過期，剩餘 {count} 筆可審核。
			</p>{/if}
		{#if draft}
			<ExpenseDrawerContent
				initialExpense={draft}
				selectedDate={taiwanDay(draft.ts)}
				dateDisabled={false}
				dateMax={taiwanDay(new Date().toISOString())}
				disableSubmitUntilChanged={false}
				submitLabel="儲存並通過"
				reviewDisabled={busy || !count}
				onReview={save}
			/>
		{:else}
			<label
				>拒絕原因（選填）<textarea disabled={busy} rows="3" bind:value={reason}
				></textarea></label
			>
			<Button disabled={busy || !count} variant="destructive" onclick={() => save()}
				>確認拒絕</Button
			>
		{/if}
		{#if message}<p role="alert" class="text-[var(--c-error)]">{message}</p>{/if}
		<Button type="button" variant="outline" disabled={busy} onclick={close}>取消</Button>
	</Dialog.Content>
</Dialog.Root>

<style>
	textarea {
		display: block;
		width: 100%;
		min-width: 0;
		margin-top: 0.25rem;
		border: 1px solid var(--border);
		border-radius: 0.5rem;
		padding: 0.5rem;
		background: var(--c-card);
	}
</style>
