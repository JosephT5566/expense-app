<script lang="ts">
	import { resolve } from '$app/paths';
	import Check from 'lucide-svelte/icons/check';
	import ChevronRight from 'lucide-svelte/icons/chevron-right';
	import type { ScheduledExpenseRow } from '$lib/types/expense';

	let { scheduledExpense }: { scheduledExpense: ScheduledExpenseRow } = $props();

	const WEEKDAYS = ['週日', '週一', '週二', '週三', '週四', '週五', '週六'] as const;
	const SHORT_WEEKDAYS = ['日', '一', '二', '三', '四', '五', '六'] as const;

	// Parse scheduled_for in Asia/Taipei (UTC+08:00) without relying on browser local timezone.
	const taipeiParts = $derived.by(() => {
		const ms = Date.parse(scheduledExpense.scheduled_for);
		const taipei = new Date(ms + 8 * 60 * 60 * 1000);
		return {
			year: taipei.getUTCFullYear(),
			month: taipei.getUTCMonth() + 1,
			day: taipei.getUTCDate(),
			weekday: WEEKDAYS[taipei.getUTCDay()]
		};
	});

	const badgeHeader = $derived(
		scheduledExpense.kind === 'recurring'
			? `首次 ${taipeiParts.month} 月`
			: `${taipeiParts.year}/${taipeiParts.month}`
	);

	const schedulePill = $derived.by(() => {
		if (scheduledExpense.kind === 'one_time') {
			return '單次';
		}
		if (scheduledExpense.recurrence_rule === 'daily') {
			return '每日';
		}
		if (scheduledExpense.recurrence_rule === 'weekly') {
			const day = SHORT_WEEKDAYS[scheduledExpense.recurrence_weekday ?? 0] ?? '';
			return `每週 ${day}`;
		}
		return `每月 ${scheduledExpense.recurrence_month_day} 日`;
	});

	const formattedAmount = $derived(`NT$ ${scheduledExpense.amount.toLocaleString('en-US')}`);
</script>

<div
	role="group"
	aria-label="已建立排程"
	class="overflow-hidden rounded-xl border border-primary/25 bg-primary/5"
>
	<div
		class="flex items-center gap-1.5 border-b border-green-600/20 bg-green-500/10 px-3 py-1.5 text-sm font-semibold text-green-700 dark:text-green-400"
	>
		<Check class="h-4 w-4 shrink-0" aria-hidden="true" />
		<span>已建立排程</span>
	</div>
	<div class="flex gap-3 px-3 py-2.5">
		<div
			class="w-[60px] shrink-0 self-start overflow-hidden rounded-[10px] border bg-card text-center"
		>
			<div
				class="whitespace-nowrap bg-primary py-0.5 text-xs font-semibold text-primary-foreground"
			>
				{badgeHeader}
			</div>
			<div class="pt-1 text-2xl font-extrabold leading-tight tabular-nums">
				{taipeiParts.day}
			</div>
			<div class="pb-1 text-xs text-muted-foreground">
				{taipeiParts.weekday}
			</div>
		</div>
		<div class="flex min-w-0 flex-1 flex-col gap-1">
			<span
				class="inline-flex self-start rounded-md bg-muted px-2 py-0.5 text-xs font-medium"
			>
				{schedulePill}
			</span>
			<div class="flex items-baseline justify-between gap-2">
				<span class="min-w-0 break-words text-base font-bold">{scheduledExpense.note}</span>
				<span class="shrink-0 whitespace-nowrap text-base font-extrabold tabular-nums">
					{formattedAmount}
				</span>
			</div>
			{#if scheduledExpense.kind === 'one_time'}
				<p class="text-xs text-muted-foreground">
					預定日期 {taipeiParts.year}/{taipeiParts.month}/{taipeiParts.day}
				</p>
			{/if}
		</div>
	</div>
	<div class="flex items-center justify-between px-3 pb-2 text-xs">
		<span class="text-muted-foreground">尚未計入支出</span>
		<a
			href={resolve('/scheduled')}
			class="inline-flex items-center gap-0.5 font-semibold text-primary underline underline-offset-2"
		>
			<span>前往預定支出</span>
			<ChevronRight class="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
		</a>
	</div>
</div>
