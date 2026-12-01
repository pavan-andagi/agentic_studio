-- Run this once, after jobs.sql. Safe to run twice.
--
-- Two things were missing, both the same mistake: a policy says who
-- may touch which rows, but a grant says whether the role may touch
-- the table at all. Postgres checks the grant first. Policies without
-- grants deny everything, quietly and with a confusing message.

-- -------------------------------------------------- 1. table grants
grant usage on schema public to anon, service_role;

-- The pod does the work, so it needs the lot. It bypasses RLS by
-- design; what it never had was permission to reach the table.
grant select, insert, update, delete on public.jobs to service_role;
grant select, update on public.settings to service_role;

-- The browser may add a job and read jobs back. Which rows, and in
-- what state, is still decided by the policies in jobs.sql - this
-- only opens the door they stand behind.
--
-- Column by column for the read, because a column-level revoke cannot
-- subtract from a table-wide grant: Postgres keeps the two privilege
-- sets apart, so "grant select on jobs" then "revoke select
-- (error_detail)" leaves the column readable. The only way to
-- withhold one is never to grant it. Withheld: error_detail, which
-- carries commands and paths from the pod; access_code; and the
-- claim bookkeeping.
revoke select on public.jobs from anon;
grant select (id, created_at, kind, prompt, character, status,
              result_path, result_text, error, owner)
  on public.jobs to anon;
grant insert on public.jobs to anon;

-- -------------------------------------- 2. checking the access code
-- The submit policy needs to compare the submitted code against the
-- settings table. But anon cannot read that table, and a policy's
-- expression runs as the role doing the insert - so the comparison
-- was always false and no browser insert could ever have worked.
--
-- A security-definer function is the way out: it runs as its owner,
-- so it can read settings, while anon only ever learns true or false.
-- The code itself is never sent to the browser, which was the point
-- of putting it in a table rather than in the page.
create or replace function public.code_ok(code text)
returns boolean
language sql
security definer
stable
set search_path = public
as $$
  select exists (
    select 1 from public.settings s
     where s.id = 1 and s.accepting and s.access_code = code);
$$;

revoke all on function public.code_ok(text) from public;
grant execute on function public.code_ok(text) to anon, service_role;

drop policy if exists submit on public.jobs;
create policy submit on public.jobs
  for insert to anon
  with check (
    status = 'queued'
    and claimed_by is null and claimed_at is null
    and result_path is null and result_text is null and error is null
    and public.code_ok(access_code)
  );

-- ------------------------------------------------ 3. the claim call
-- Belt and braces: jobs.sql revokes EXECUTE from PUBLIC, which in
-- Postgres means every role including service_role, so the grant has
-- to put it back. Harmless if it is already there.
grant execute on function public.claim_job(text) to service_role;
