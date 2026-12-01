-- The job queue.
--
-- Run this once in the Supabase SQL editor. It creates the table the
-- website inserts into and the pod reads from, the rules that make the
-- anon key safe to publish in public JavaScript, and the one function
-- that hands out work without two workers ever taking the same row.
--
-- The site never talks to the pod. A visitor inserts a row; the pod,
-- when it is awake, comes looking. Everything below exists to make
-- that one sentence safe.

-- ------------------------------------------------------------ table
create table if not exists public.jobs (
  id            uuid primary key default gen_random_uuid(),
  created_at    timestamptz not null default now(),

  kind          text not null check (kind in ('describe', 'propose', 'swap')),
  prompt        text,
  character     text,                  -- preset name, or free text
  source_path   text,                  -- uploaded picture, storage key
  reference_path text,                 -- optional reference, storage key

  -- The staging gate. Nobody can submit without the current code, so
  -- "public" stays a thing you switch on deliberately rather than
  -- something that happens on a push.
  access_code   text,

  status        text not null default 'queued'
                check (status in ('queued', 'running', 'done', 'failed')),
  claimed_at    timestamptz,
  claimed_by    text,                  -- which pod, so a stuck row is traceable

  result_path   text,                  -- finished picture, storage key
  result_text   text,                  -- for 'propose', the written prompt

  -- Two error columns on purpose. The short one is written for the
  -- person who submitted the job and says what happened. The long one
  -- is the command and the log tail, which name paths on the pod and
  -- are nobody else's business - the grant below keeps it from the
  -- browser, since row-level rules cannot hide a single column.
  error         text,
  error_detail  text,

  -- The browser makes this up and keeps it in localStorage. It is how
  -- a stranger reads their own job back without ever signing in.
  owner         uuid not null
);

-- Only the queued rows are ever scanned for work, so that is the only
-- index worth having.
create index if not exists jobs_queue
  on public.jobs (created_at)
  where status = 'queued';

create index if not exists jobs_owner on public.jobs (owner);

-- ------------------------------------------------- the current code
-- One row, so the code can be changed from a phone without a deploy.
create table if not exists public.settings (
  id          int primary key default 1 check (id = 1),
  access_code text not null default 'change-me',
  accepting   boolean not null default true
);
insert into public.settings (id) values (1) on conflict do nothing;

-- ------------------------------------------------------- the rules
alter table public.jobs enable row level security;
alter table public.settings enable row level security;

-- Anyone holding the anon key may queue work - but only queued work,
-- only unclaimed, only with the current code, and only while the
-- switch is on. They cannot set a status, a result or a claim.
drop policy if exists submit on public.jobs;
create policy submit on public.jobs
  for insert to anon
  with check (
    status = 'queued'
    and claimed_by is null and claimed_at is null
    and result_path is null and result_text is null and error is null
    and exists (select 1 from public.settings s
                where s.id = 1 and s.accepting
                  and s.access_code = jobs.access_code)
  );

-- You may read a row if you can name its owner token. Guessing one is
-- guessing a uuid4.
drop policy if exists mine on public.jobs;
create policy mine on public.jobs
  for select to anon
  using (owner = nullif(current_setting('request.headers', true)::json
                        ->>'x-owner', '')::uuid);

-- No update and no delete policy exists for anon, so neither is
-- possible. Only the service key, which lives on the pod, can change
-- a row - and it bypasses all of this by design.

-- The one column a reader must not have, even on their own row.
revoke select (error_detail) on public.jobs from anon;

-- Nobody reads the settings table from the browser. The insert policy
-- above checks it server-side, which is the whole point: the code is
-- never sent to a visitor, only compared against what they sent.
drop policy if exists no_peeking on public.settings;
create policy no_peeking on public.settings for select to anon using (false);

-- --------------------------------------------------- handing out work
-- Two pods, or one pod restarted mid-job, must never run the same row
-- twice. "for update skip locked" is what makes that safe without a
-- lock table: a row being handed to one worker is invisible to the
-- next, and the next takes the one after it instead.
--
-- It also reclaims anything left running for over half an hour. That
-- is a pod that died, not a job that is slow: an image is seconds.
create or replace function public.claim_job(worker text)
returns setof public.jobs
language plpgsql
security definer
as $$
begin
  update public.jobs
     set status = 'queued', claimed_by = null, claimed_at = null
   where status = 'running'
     and claimed_at < now() - interval '30 minutes';

  return query
  update public.jobs j
     set status = 'running', claimed_at = now(), claimed_by = worker
   where j.id = (
     select id from public.jobs
      where status = 'queued'
      order by created_at
      limit 1
      for update skip locked)
  returning j.*;
end;
$$;

-- Only the pod may call it.
--
-- Order matters here, and the first line is sharper than it looks:
-- PUBLIC in Postgres means every role, and EXECUTE on a new function
-- is granted to PUBLIC by default. So the revoke takes the permission
-- away from service_role as well, and the grant has to put it back.
-- Revoking without granting leaves the pod with a 403 and the queue
-- unservable.
revoke all on function public.claim_job(text) from public, anon;
grant execute on function public.claim_job(text) to service_role;

-- ----------------------------------------------------------- storage
-- uploads is private: things are put in, nothing is read back out of
-- it except by the pod, which holds the service key.
-- results is public: these are finished pictures meant to be looked
-- at, and a public URL is one less moving part than a signed one.
insert into storage.buckets (id, name, public)
values ('uploads', 'uploads', false), ('results', 'results', true)
on conflict (id) do update set public = excluded.public;

-- The browser may add a file to uploads and do nothing else with it:
-- no reading, no listing, no overwriting someone else's.
drop policy if exists put_upload on storage.objects;
create policy put_upload on storage.objects
  for insert to anon
  with check (bucket_id = 'uploads');

-- Finished pictures are readable by anyone holding the link, which is
-- what "public bucket" means. Only the pod can write them.
drop policy if exists read_result on storage.objects;
create policy read_result on storage.objects
  for select to anon
  using (bucket_id = 'results');
