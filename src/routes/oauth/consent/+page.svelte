<script lang="ts">
	import { resolve } from '$app/paths';
	import { user } from '$lib/stores/session.store';
	import AuthModal from '$lib/components/ui/AuthModal.svelte';
	import { loadConsent, submitConsent } from '$lib/oauth/consent';
	import type { PageProps } from './$types';

	let { data }: PageProps = $props();
	const id = $derived(data.authorizationId);
	const userId = $derived($user?.id);
	const email = $derived($user?.email);
	const account = $derived($user?.display_name || $user?.email.split('@')[0] || '');
	type Consent = Awaited<ReturnType<typeof loadConsent>>;
	let result = $state<Consent | 'failed' | 'submitFailed' | null>(null);
	let submitting = $state(false);
	let generation = 0;
	$effect(() => {
		const request = id;
		const current = userId && email !== undefined ? { id: userId, email } : null;
		const token = ++generation;
		result = null;
		submitting = false;
		if (request && current) {
			loadConsent(request, current)
				.then((response) => {
					if (token !== generation) {
						return;
					}
					if (response.kind === 'redirect') {
						window.location.assign(response.url);
					} else {
						result = response;
					}
				})
				.catch((error) => {
					if (token === generation) {
						result =
							error?.status === 403 || error?.code === '42501'
								? { kind: 'blocked' }
								: 'failed';
					}
				});
		}
		return () => {
			generation++;
		};
	});

	async function submit(approve: boolean) {
		if (!id || submitting || typeof result !== 'object' || result?.kind !== 'ready') {
			return;
		}
		submitting = true;
		const token = generation;
		try {
			const url = await submitConsent(id, approve, result.redirectUri);
			if (token === generation) {
				window.location.assign(url);
			}
		} catch {
			if (token === generation) {
				result = 'submitFailed';
			}
		}
	}
</script>

<svelte:head><title>JoPie 授權</title></svelte:head>
<section
	class="card mx-auto mt-2 w-full max-w-[440px] p-6 [overflow-wrap:anywhere]"
	aria-live="polite"
>
	{#if !id || typeof result === 'string' || result?.kind === 'blocked'}
		<div class="text-center" role="alert">
			<div class="text-2xl text-[var(--c-primary)]" aria-hidden="true">⚠</div>
			{#if result === 'submitFailed'}
				<h2>無法送出授權決定</h2>
				<p>請回到原本的應用程式，重新連接 JoPie。</p>
			{:else if result && typeof result === 'object' && result.kind === 'blocked'}
				<h2>帳號不在家庭白名單</h2>
				<p>此帳號無法授權應用程式存取 JoPie。</p>
			{:else}
				<h2>無法載入授權請求</h2>
				<p>這個授權連結無效或已過期。請回到原本的應用程式，重新連接 JoPie。</p>
			{/if}
			<a href={resolve('/')} data-sveltekit-reload class="btn mt-5 block border"
				>回到 JoPie 首頁</a
			>
		</div>
	{:else if !$user}
		<h2 class="text-center">應用程式想要存取你的 JoPie</h2>
		<AuthModal
			returnTo={resolve('/oauth/consent') + '?authorization_id=' + encodeURIComponent(id)}
		/>
	{:else if result?.kind === 'ready'}
		{@const client = result.client}
		<div class="flex flex-col items-center gap-2.5 text-center">
			{#if client.logo}
				<img
					class="size-14 rounded-xl object-contain"
					src={client.logo}
					referrerpolicy="no-referrer"
					alt=""
				/>
			{:else}
				<div
					class="grid size-14 place-items-center rounded-xl bg-[var(--c-primary)] text-2xl font-semibold text-white"
				>
					{Array.from(client.name)[0]}
				</div>
			{/if}
			<h2>「<bdi>{client.name}</bdi>」想要存取你的 JoPie</h2>
			<small
				>{client.website ?? ''}{client.website && client.destination
					? ' · '
					: ''}{client.destination ? '返回至 ' + client.destination : ''}</small
			>
		</div>
		<small class="mt-5 block">這個應用程式將可以：</small>
		<ul>
			{#each result.permissions as permission (permission.title)}
				<li class="mt-2 flex gap-3 rounded-xl bg-[var(--c-bg)] p-3">
					<svg
						aria-hidden="true"
						class="mt-1 size-5 shrink-0"
						viewBox="0 0 24 24"
						fill="none"
						stroke="currentColor"
						stroke-width="2"
						><path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z" /><circle
							cx="12"
							cy="12"
							r="3"
						/></svg
					>
					<div>
						<strong>{permission.title}</strong>
						<span class="rounded-full bg-[var(--c-card)] px-2 py-1 text-xs"
							>{permission.tag}</span
						>
						<small class="mt-1 block">{permission.description}</small>
					</div>
				</li>
			{/each}
		</ul>
		<div class="mt-4 flex items-center gap-2 border-t border-[var(--c-border)] pt-4">
			<small class="mr-auto shrink-0">登入帳號</small>
			<span
				class="grid size-8 shrink-0 place-items-center rounded-full bg-[var(--c-accent)] text-white"
				>{Array.from(account)[0]}</span
			>
			<div>{account}<small class="block">{$user.email}</small></div>
		</div>
		<small class="mt-4 block">只授權你信任的應用程式。</small>
		<div class="mt-4 grid grid-cols-2 gap-2.5">
			<button class="btn border" disabled={submitting} onclick={() => submit(false)}
				>拒絕</button
			>
			<button class="btn btn-primary" disabled={submitting} onclick={() => submit(true)}
				>同意授權</button
			>
		</div>
	{:else}
		<p class="text-center">正在載入授權請求…</p>
	{/if}
</section>

<style>
	h2 {
		font-size: 1.125rem;
		font-weight: 600;
	}
	small,
	p {
		color: var(--c-text-muted);
	}
	p {
		margin-top: 0.5rem;
	}
</style>
