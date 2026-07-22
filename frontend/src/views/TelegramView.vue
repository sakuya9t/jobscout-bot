<template>
  <section class="panel">
    <div class="surface">
      <h2>Telegram</h2>
      <p class="muted">Deliver the daily report over Telegram. Save your bot token, then DM
        the bot the start code and link the chat.</p>

      <form class="form" @submit.prevent="onSave">
        <div class="field">
          <label for="tgToken">Bot token</label>
          <input id="tgToken" v-model="token" type="password" autocomplete="off" />
          <span class="muted hint">{{ tokenHint }}</span>
        </div>

        <div class="link-status">
          <template v-if="config?.linked">
            ✅ Linked to chat <code>{{ config.chat_id }}</code>.
            <button type="button" class="ghost sm" :disabled="busy" @click="onRegen">Re-link with a new code</button>
          </template>
          <template v-else-if="config?.link_code">
            Not linked yet. DM your bot <code>/start {{ config.link_code }}</code>, then click <b>Link chat</b>.
            <button type="button" class="ghost sm" :disabled="busy" @click="onRegen">New code</button>
          </template>
          <template v-else>
            Not linked.
            <button type="button" class="ghost sm" :disabled="busy" @click="onRegen">Generate link code</button>
          </template>
        </div>

        <fieldset class="subs">
          <legend>Message subscriptions</legend>
          <p class="muted hint">Choose which Telegram messages this bot sends you. Saved with the form.</p>

          <label class="sub">
            <input type="checkbox" v-model="subs.notify_new_match" :disabled="busy" />
            <span class="sub-text">
              <span class="sub-title">New job match alerts</span>
              <span class="muted hint">When a newly posted job matches one of your interests above its score threshold.</span>
            </span>
          </label>

          <label class="sub">
            <input type="checkbox" v-model="subs.notify_auto_apply" :disabled="busy" />
            <span class="sub-text">
              <span class="sub-title">Auto application alerts</span>
              <span class="muted hint">When an application is submitted automatically on your behalf.</span>
            </span>
          </label>

          <label class="sub">
            <input type="checkbox" v-model="subs.notify_weekly_report" :disabled="busy" />
            <span class="sub-text">
              <span class="sub-title">Weekly report</span>
              <span class="muted hint">A weekly summary of the positions you applied to.</span>
            </span>
          </label>

          <label class="sub">
            <input type="checkbox" v-model="subs.notify_security" :disabled="busy" />
            <span class="sub-text">
              <span class="sub-title">Security alerts</span>
              <span class="muted hint">When your password is changed or a password reset is requested.</span>
            </span>
          </label>
        </fieldset>

        <div class="actions">
          <button type="submit" :disabled="busy">Save</button>
          <button type="button" class="ghost" :disabled="busy" @click="onLink">Link chat</button>
          <button type="button" class="ghost" :disabled="busy" @click="onTest">Test</button>
          <span class="status" :class="statusClass">{{ status }}</span>
        </div>
      </form>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from "vue";
import { ApiError } from "@/api/client";
import type { TelegramConfigIn } from "@/api/types";
import { useTelegramStore } from "@/stores/telegram";

const store = useTelegramStore();
const config = computed(() => store.config);

const token = ref("");
const status = ref("");
const statusOk = ref(false);
const busy = ref(false);

// Local toggle state, mirrored from the server whenever config (re)loads so an
// external change is reflected; the form's Save writes it back.
const subs = reactive({
  notify_new_match: true,
  notify_auto_apply: true,
  notify_weekly_report: true,
  notify_security: true,
});
watch(
  config,
  (c) => {
    if (!c) return;
    subs.notify_new_match = c.notify_new_match;
    subs.notify_auto_apply = c.notify_auto_apply;
    subs.notify_weekly_report = c.notify_weekly_report;
    subs.notify_security = c.notify_security;
  },
  { immediate: true },
);

const tokenHint = computed(() =>
  config.value?.has_token
    ? "A bot token is saved — leave blank to keep it, or paste a new one to replace it."
    : "No bot token saved yet — paste your bot token and Save.",
);
const statusClass = computed(() => (status.value && statusOk.value ? "ok" : status.value ? "err" : ""));

async function run(label: string, fn: () => Promise<void>): Promise<void> {
  busy.value = true;
  status.value = label;
  statusOk.value = false;
  try {
    await fn();
  } catch (e) {
    status.value = e instanceof ApiError ? e.message : "Something went wrong";
  } finally {
    busy.value = false;
  }
}

function onSave(): Promise<void> {
  return run("Saving…", async () => {
    const body: TelegramConfigIn = {
      notify_new_match: subs.notify_new_match,
      notify_auto_apply: subs.notify_auto_apply,
      notify_weekly_report: subs.notify_weekly_report,
      notify_security: subs.notify_security,
    };
    if (token.value.trim()) body.bot_token = token.value;
    await store.save(body);
    token.value = "";
    status.value = "Saved.";
    statusOk.value = true;
  });
}

function onLink(): Promise<void> {
  return run("Looking for your /start message…", async () => {
    const r = await store.link();
    status.value = (r.ok ? "✓ " : "✗ ") + r.detail;
    statusOk.value = r.ok;
  });
}

function onTest(): Promise<void> {
  return run("Sending a test message…", async () => {
    const r = await store.test();
    status.value = (r.ok ? "✓ " : "✗ ") + r.detail;
    statusOk.value = r.ok;
  });
}

function onRegen(): Promise<void> {
  return run("", () => store.regenCode());
}

onMounted(() => void store.load());
</script>

<style scoped>
.surface {
  background: var(--surface); border: 1px solid var(--line); border-radius: 16px;
  padding: 20px; box-shadow: var(--shadow-xs);
}
.form { display: grid; gap: 14px; margin-top: 14px; max-width: 560px; }
.field { display: grid; gap: 6px; }
.field > label { font-size: 13px; color: var(--muted); }
.hint { font-size: 12px; }
.link-status {
  font-size: 13px; padding: 10px 12px; border: 1px solid var(--line); border-radius: 8px;
  background: var(--surface-soft); display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
}
.link-status code {
  min-width: 0; max-width: 100%; padding: 1px 5px; border-radius: 5px;
  background: var(--surface); overflow-wrap: anywhere;
}
.subs {
  display: grid; gap: 12px; margin: 0; padding: 14px 16px;
  border: 1px solid var(--line); border-radius: 12px; background: var(--surface-soft);
}
.subs > legend { padding: 0 6px; font-size: 13px; font-weight: 600; }
.subs > .hint { margin: 0; }
.sub { display: flex; align-items: flex-start; gap: 10px; cursor: pointer; }
/* Neutralise the global `input { width:100%; min-height:40px; padding… }` rule
   (tokens.css) so the checkbox stays a small native control instead of a giant box. */
.sub > input[type="checkbox"] {
  flex: none; width: 16px; height: 16px; min-height: 0; margin: 2px 0 0; padding: 0;
  accent-color: var(--interactive-primary-bg); cursor: pointer;
}
.sub-text { display: grid; gap: 2px; min-width: 0; }
.sub-title { font-size: 14px; color: var(--text-body); }
.actions { display: flex; flex-wrap: wrap; align-items: center; gap: 12px; }
.ghost.sm { padding: 4px 10px; min-height: 30px; font-size: 12px; }
.status { font-size: 13px; color: var(--muted); }
.status.ok { color: var(--text-success); }
.status.err { color: var(--text-error); }
@media (max-width: 560px) {
  .surface { padding: 16px; }
  .subs { padding-inline: 12px; min-width: 0; }
}
</style>
