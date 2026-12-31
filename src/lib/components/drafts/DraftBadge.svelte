<script lang="ts">
	import { pendingCount } from '$lib/stores/expense-drafts.store';
</script>

{#if $pendingCount}
	<span
		class="inline-flex min-w-5 h-5 items-center justify-center rounded-full bg-red-600 px-1 text-xs font-semibold text-white"
		>{$pendingCount > 99 ? '99+' : $pendingCount}</span
	>
{/if}
