<script lang="ts">
	import ThumbsUp from 'lucide-svelte/icons/thumbs-up';
	import ThumbsDown from 'lucide-svelte/icons/thumbs-down';
	import type { FeedbackState } from './persisted';
	import { chat } from './conversation.svelte';
	let { feedback, requestId }: { feedback: FeedbackState; requestId?: string } = $props();
	const choices = [
		{ rating: 'up', label: '讚，這次 AI 記帳結果正確', Icon: ThumbsUp },
		{ rating: 'down', label: '倒讚，這次 AI 記帳結果有誤', Icon: ThumbsDown }
	] as const;
</script>

{#if feedback.feedbackTargetRequestId}
	<div class="flex items-center justify-end">
		<span role="status" class="whitespace-nowrap text-xs text-muted-foreground"
			>{feedback.feedbackRating ? '已收到回饋' : ''}</span
		>
		{#each choices as { rating, label, Icon } (rating)}
			<button
				type="button"
				aria-label={label}
				aria-pressed={feedback.feedbackRating === rating}
				class="flex size-11 shrink-0 items-center justify-center rounded-full text-muted-foreground hover:bg-muted aria-pressed:bg-primary/15 aria-pressed:text-primary"
				onclick={() => chat.rate(feedback, requestId, rating)}
			>
				<Icon class="size-5" aria-hidden="true" />
			</button>
		{/each}
	</div>
{/if}
