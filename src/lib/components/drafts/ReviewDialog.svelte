<script lang="ts">
	import * as Dialog from '$lib/components/shadcn/dialog';
	import { Button } from '$lib/components/shadcn/button';
	import { allowedUserInfo, allowedUsers } from '$lib/stores/appSetting.store';
	import { expenseOptions } from '$lib/stores/categories.store';
	import { accountIdentity, user } from '$lib/stores/session.store';
	import type { ExpenseDraftRow, ApproveDraftExpenseInput } from '$lib/types/expense-draft';
	import { editPayload, equalShares, taiwanDay } from './drafts';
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
	const initial = untrack(() => draft);
	let note = $state(initial?.note ?? '');
	let amount = $state(initial?.amount ?? 0);
	let day = $state(initial ? taiwanDay(initial.ts) : '');
	let category = $state(initial?.category_id ?? '');
	let payer = $state(initial?.payer_email ?? '');
	let shares = $state({ ...initial?.shares_json });
	const removed = $derived(
		Object.keys(initial?.shares_json ?? {}).filter((email) => !$allowedUsers.includes(email))
	);
	let reason = $state('');
	let busy = $state(false);
	let message = $state('');
	async function save(e: SubmitEvent) {
		e.preventDefault();
		if (!current() || busy || !count) {
			return;
		}
		busy = true;
		try {
			const expense = draft
				? editPayload(
						{
							note,
							amount,
							day,
							category_id: category,
							payer_email: payer,
							scope: draft.scope,
							shares_json: Object.fromEntries(
								Object.entries(shares).filter(([email]) =>
									$allowedUsers.includes(email)
								)
							)
						},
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
	open={true}
	onOpenChange={(open) => {
		if (!open && !busy) {
			close();
		}
	}}
>
	<Dialog.Content class="max-h-[85dvh] overflow-y-auto sm:max-w-md">
		<Dialog.Header
			><Dialog.Title>{draft ? '修改草稿' : '拒絕 ' + count + ' 筆草稿？'}</Dialog.Title>
			<Dialog.Description
				>{draft
					? (draft.scope === 'personal' ? '個人' : '家庭') +
						'支出 · 審核時不可變更個人／家庭類型'
					: '拒絕後無法再通過入帳。'}</Dialog.Description
			></Dialog.Header
		>
		<form onsubmit={save} class="space-y-4 text-sm">
			{#if !busy && count < originalCount}<p role="alert">
					部分草稿已由其他成員審核或已過期，剩餘 {count} 筆可審核。
				</p>{/if}
			{#if draft}
				<label>支出說明<input required bind:value={note} /></label>
				<div class="grid grid-cols-2 gap-3">
					<label
						>金額（TWD）<input
							type="number"
							min="1"
							required
							bind:value={amount}
						/></label
					>
					<label
						>日期<input
							required
							type="date"
							max={taiwanDay(new Date().toISOString())}
							bind:value={day}
						/></label
					>
				</div>
				<label
					>分類<select required bind:value={category}
						>{#each $expenseOptions as c (c.value)}<option value={c.value}
								>{c.label}</option
							>{/each}</select
					></label
				>
				{#if draft.scope === 'household'}
					{#if removed.length}<p role="alert">
							已移除不在家庭中的成員（{removed.join('、')}），請重新確認分攤金額。
						</p>{/if}
					<label
						>付款人<select bind:value={payer}
							>{#each $allowedUsers as email (email)}<option value={email}
									>{$allowedUserInfo[email]?.name ?? email}</option
								>{/each}</select
						></label
					>
					<div class="flex items-center justify-between">
						自訂分攤<Button
							type="button"
							variant="outline"
							onclick={() =>
								(shares = equalShares(amount, Object.keys(shares), $allowedUsers))}
							>平均分攤</Button
						>
					</div>
					{#each $allowedUsers as email (email)}
						<div class="grid grid-cols-2 items-center gap-3">
							<label class="flex items-center gap-2 [overflow-wrap:anywhere]"
								><input
									type="checkbox"
									checked={email in shares}
									onchange={(e) => {
										if (e.currentTarget.checked) {
											shares[email] = 0;
										} else {
											delete shares[email];
										}
									}}
								/>{$allowedUserInfo[email]?.name ?? email}</label
							>
							{#if email in shares}<input
									type="number"
									min="0"
									required
									aria-label={($allowedUserInfo[email]?.name ?? email) +
										'分攤金額'}
									bind:value={shares[email]}
								/>{/if}
						</div>
					{/each}
				{:else}<p>個人支出，由本人全額負擔。</p>{/if}
			{:else}
				<label>拒絕原因（選填）<textarea rows="3" bind:value={reason}></textarea></label>
			{/if}
			{#if message}<p role="alert" class="text-red-600">{message}</p>{/if}
			<div class="flex justify-end gap-2">
				<Button type="button" variant="outline" disabled={busy} onclick={close}>取消</Button
				><Button
					type="submit"
					disabled={busy || !count}
					variant={draft ? 'default' : 'destructive'}
					>{draft ? '儲存並通過' : '確認拒絕'}</Button
				>
			</div>
		</form>
	</Dialog.Content>
</Dialog.Root>

<style>
	input:not([type='checkbox']),
	select,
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
