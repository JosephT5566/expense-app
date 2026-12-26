-- DISPOSABLE SYNTHETIC FRONTEND-CONTRACT FIXTURE, NOT THE DEPLOYED SCHEMA.
-- Apply only to project_id=jopie-semantic-entry-test, before the draft migration.
create table public.app_settings (id boolean primary key default true, allowed_emails text[] not null);
insert into public.app_settings values (true, array['a@example.test','b@example.test']);
create table public.categories (id uuid primary key, name text not null, kind text not null, sort_order integer default 0);
insert into public.categories values ('11111111-1111-4111-8111-111111111111','其他','expense',0);
create table public.expenses (
 id uuid primary key default gen_random_uuid(), payer_email text not null, note text not null check(note <> 'fixture_insert_failure'),
 amount numeric not null check(amount>0), currency text not null, ts timestamptz not null,
 scope text not null, shares_json jsonb not null, category_id uuid references public.categories,
 is_settled boolean not null, meta text not null default '', notes text,
 created_at timestamptz not null default now(), updated_at timestamptz not null default now()
);
create table public.scheduled_expenses (
 id uuid primary key default gen_random_uuid(), owner_email text not null, payer_email text not null,
 note text not null, amount numeric not null check(amount>0), currency text not null default 'TWD',
 scheduled_for timestamptz not null, timezone text not null default 'Asia/Taipei',
 scope text not null check(scope in ('personal','household')), shares_json jsonb not null default '{}'::jsonb,
 category_id uuid references public.categories on delete set null,
 kind text not null default 'one_time' check(kind in ('one_time','recurring')),
 recurrence_rule text check(recurrence_rule is null or recurrence_rule in ('daily','weekly','monthly')),
 recurrence_weekday integer check(recurrence_weekday is null or (recurrence_weekday>=0 and recurrence_weekday<=6)),
 recurrence_month_day integer check(recurrence_month_day is null or (recurrence_month_day>=1 and recurrence_month_day<=31)),
 status text not null default 'pending' check(status in ('pending','confirmed','cancelled')),
 created_expense_id uuid references public.expenses on delete set null,
 created_at timestamptz not null default now(), updated_at timestamptz not null default now(),
 constraint recurring_requires_rule check(kind='one_time' or recurrence_rule is not null),
 constraint weekly_requires_weekday check(recurrence_rule<>'weekly' or recurrence_weekday is not null),
 constraint monthly_requires_month_day check(recurrence_rule<>'monthly' or recurrence_month_day is not null)
);
create function public.semantic_fixture_allowed() returns boolean language sql stable security definer set search_path='' as $$
 select exists(select 1 from public.app_settings where id=true and (auth.jwt()->>'email')=any(allowed_emails));
$$;
revoke all on function public.semantic_fixture_allowed() from public;
grant execute on function public.semantic_fixture_allowed() to authenticated;
alter table public.expenses enable row level security;
alter table public.scheduled_expenses enable row level security;
alter table public.categories enable row level security;
alter table public.app_settings enable row level security;
create policy fixture_expenses on public.expenses to authenticated using (public.semantic_fixture_allowed() and (scope='household' or payer_email=auth.jwt()->>'email')) with check (public.semantic_fixture_allowed() and (scope='household' or payer_email=auth.jwt()->>'email'));
create policy fixture_scheduled_select on public.scheduled_expenses for select to authenticated using (owner_email=auth.jwt()->>'email');
create policy fixture_scheduled_insert on public.scheduled_expenses for insert to authenticated with check (owner_email=auth.jwt()->>'email');
create policy fixture_scheduled_update on public.scheduled_expenses for update to authenticated using (owner_email=auth.jwt()->>'email') with check (owner_email=auth.jwt()->>'email');
create policy fixture_scheduled_delete on public.scheduled_expenses for delete to authenticated using (owner_email=auth.jwt()->>'email');
create policy fixture_categories on public.categories for select to authenticated using (public.semantic_fixture_allowed());
create policy fixture_settings on public.app_settings for select to authenticated using (public.semantic_fixture_allowed());
grant select,insert,update,delete on public.expenses,public.scheduled_expenses to authenticated;
grant select on public.app_settings,public.categories to authenticated;
grant all on public.expenses,public.scheduled_expenses,public.app_settings,public.categories to service_role;
notify pgrst,'reload schema';
