<script setup>
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import StaffAuthPanel from '../components/StaffAuthPanel.vue'
import ClinicalSummaryPanel from '../components/ClinicalSummaryPanel.vue'
import AuditTrailPanel from '../components/AuditTrailPanel.vue'
import { api, clearAuthToken, formatApiError } from '../api.js'

// Clinician dashboard: invite a patient, watch interviews come in live,
// review the summary, alerts and transcript.
const POLL_MS = 5000
const staffUsername = ref(null)
const sessions = ref([])
const selectedId = ref(null)
const transcript = ref([])
const error = ref(null)
const invite = ref({ ref: '', age: 55, obstetric: false, emergency: false })
const inviteBusy = ref(false)
const inviteRejection = ref(null)
const copied = ref(false)
const clinical = ref(null)
const audit = ref(null)
const transcriptBox = ref(null)
let timer = null

const selected = computed(() => sessions.value.find((s) => s.session_id === selectedId.value) ?? null)
const patientLink = computed(() =>
  selectedId.value ? `${window.location.origin}/patient?session=${selectedId.value}` : '',
)
const canShare = typeof navigator !== 'undefined' && Boolean(navigator.share)

function ago(iso) {
  const seconds = Math.max(0, (Date.now() - new Date(iso.endsWith('Z') ? iso : iso + 'Z').getTime()) / 1000)
  if (seconds < 60) return 'just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)} min ago`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)} h ago`
  return `${Math.floor(seconds / 86400)} d ago`
}

async function refreshList() {
  try {
    sessions.value = await api.listSessions()
  } catch (e) {
    if (e.status === 401) return signedOut()
    error.value = formatApiError(e)
  }
}

async function refreshSelected(force = false) {
  if (!selectedId.value) return
  const id = selectedId.value
  try {
    const turns = await api.getTranscript(id)
    if (id !== selectedId.value) return
    const changed = turns.length !== transcript.value.length
    transcript.value = turns
    if (changed || force) {
      // New activity: refresh the summary and audit too, and follow the conversation.
      clinical.value?.load()
      audit.value?.load()
      await nextTick()
      if (transcriptBox.value) transcriptBox.value.scrollTop = transcriptBox.value.scrollHeight
    }
  } catch (e) {
    if (e.status === 401) signedOut()
  }
}

async function tick() {
  if (document.hidden) return
  await refreshList()
  await refreshSelected()
}

async function onAuthenticated({ username }) {
  staffUsername.value = username
  await refreshList()
  timer = setInterval(tick, POLL_MS)
}

function signedOut() {
  clearInterval(timer)
  clearAuthToken()
  staffUsername.value = null
  sessions.value = []
  selectedId.value = null
}

async function signOut() {
  try {
    await api.logout()
  } catch (e) {
    // already invalid -- signing out locally still proceeds
  }
  signedOut()
}

async function select(id) {
  selectedId.value = id
  transcript.value = []
  copied.value = false
  await refreshSelected(true)
}

async function invitePatient() {
  inviteBusy.value = true
  inviteRejection.value = null
  error.value = null
  try {
    const created = await api.createSession({
      subject_ref: invite.value.ref.trim() || `Patient ${sessions.value.length + 1}`,
      age_years: invite.value.age ? Number(invite.value.age) : null,
      age_source: 'booking_feed',
      is_obstetric_procedure: invite.value.obstetric,
      is_emergency_listing: invite.value.emergency,
    })
    invite.value.ref = ''
    await refreshList()
    await select(created.session_id)
  } catch (e) {
    if (e.status === 422) inviteRejection.value = e.body?.detail?.reasons ?? ['Not eligible']
    else error.value = formatApiError(e)
  } finally {
    inviteBusy.value = false
  }
}

async function copyLink() {
  try {
    await navigator.clipboard.writeText(patientLink.value)
    copied.value = true
  } catch (e) {
    window.prompt('Copy this link:', patientLink.value)
  }
}

function shareLink() {
  navigator.share({ title: 'Your pre-operative questions', url: patientLink.value }).catch(() => {})
}

onBeforeUnmount(() => clearInterval(timer))
</script>

<template>
  <main class="staff">
    <header class="bar">
      <div>
        <h1>Clinician dashboard</h1>
        <p class="hint">Pre-operative assessments. <strong>Demo only: no real patient information.</strong></p>
      </div>
      <div v-if="staffUsername" class="signed-in">
        {{ staffUsername }} · <button class="link" @click="signOut">Sign out</button>
      </div>
    </header>

    <StaffAuthPanel v-if="!staffUsername" @authenticated="onAuthenticated" />

    <div v-else class="layout">
      <aside>
        <section class="card">
          <h2>Invite a patient</h2>
          <label>Reference <input v-model="invite.ref" placeholder="e.g. Bed 4 / MRN (demo)" /></label>
          <label>Age (from booking) <input v-model="invite.age" type="number" min="0" /></label>
          <label class="check"><input v-model="invite.obstetric" type="checkbox" /> Obstetric procedure</label>
          <label class="check"><input v-model="invite.emergency" type="checkbox" /> Emergency listing</label>
          <button :disabled="inviteBusy" @click="invitePatient">Create patient link</button>
          <div v-if="inviteRejection" class="alert alert-block">
            <strong>Not eligible for the online assessment:</strong>
            <ul><li v-for="r in inviteRejection" :key="r">{{ r }}</li></ul>
          </div>
        </section>

        <section class="card list">
          <h2>Patients</h2>
          <p v-if="!sessions.length" class="hint">No sessions yet.</p>
          <button
            v-for="s in sessions"
            :key="s.session_id"
            class="row"
            :class="{ active: s.session_id === selectedId }"
            @click="select(s.session_id)"
          >
            <span class="name">{{ s.subject_ref }}</span>
            <span class="badges">
              <span v-if="s.critical_alerts" class="badge critical">{{ s.critical_alerts }} critical</span>
              <span v-if="s.urgent_alerts" class="badge urgent">{{ s.urgent_alerts }} urgent</span>
              <span v-if="s.last_signed_off" class="badge signed">signed off</span>
            </span>
            <span class="meta">
              {{ s.status === 'INITIALISE' ? 'invited, not started' : s.status.toLowerCase() }}
              · {{ s.questions_asked }} asked · {{ ago(s.last_activity) }}
            </span>
          </button>
        </section>
      </aside>

      <section v-if="selected" class="detail">
        <div class="card">
          <h2>{{ selected.subject_ref }}</h2>
          <p class="hint">Send the patient this link — it works on their phone, and they can pause and come back to it:</p>
          <div class="linkrow">
            <input :value="patientLink" readonly @focus="$event.target.select()" />
            <button @click="copyLink">{{ copied ? 'Copied ✓' : 'Copy' }}</button>
            <button v-if="canShare" class="secondary" @click="shareLink">Share</button>
          </div>
          <p class="hint">
            <a :href="patientLink" target="_blank" rel="noopener">Open the patient screen</a> ·
            <a :href="`/engine?session=${selected.session_id}`" target="_blank" rel="noopener">Engine view</a>
            · updates every few seconds
          </p>
        </div>

        <ClinicalSummaryPanel
          v-if="selected.status !== 'INITIALISE'"
          ref="clinical"
          @changed="refreshList"
          :key="`c-${selected.session_id}`"
          :session-id="selected.session_id"
        />

        <section class="card">
          <h2>Conversation</h2>
          <p v-if="!transcript.length" class="hint">The patient hasn't started yet.</p>
          <div ref="transcriptBox" class="transcript">
            <div
              v-for="(t, i) in transcript"
              :key="i"
              class="turn"
              :class="[t.speaker.toLowerCase(), { safety: t.safety_message }]"
            >
              <span class="who">{{ t.speaker === 'PATIENT' ? 'Patient' : t.safety_message ? 'Safety message' : 'Assistant' }}</span>
              {{ t.content }}
            </div>
          </div>
        </section>

        <details class="card">
          <summary>Audit trail</summary>
          <AuditTrailPanel ref="audit" :key="`a-${selected.session_id}`" :session-id="selected.session_id" />
        </details>
      </section>
      <section v-else class="detail hint empty">Select a patient, or invite one.</section>
    </div>

    <p v-if="error" class="alert alert-error">{{ error }}</p>
  </main>
</template>

<style scoped>
.staff {
  max-width: 1200px;
}
.bar {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 1rem;
  flex-wrap: wrap;
}
.signed-in {
  font-size: 0.9rem;
  color: var(--muted);
}
button.link {
  background: none;
  color: var(--accent);
  padding: 0;
  font-weight: 600;
}
.layout {
  display: grid;
  grid-template-columns: minmax(16rem, 22rem) 1fr;
  gap: 1.25rem;
  align-items: start;
}
@media (max-width: 800px) {
  .layout {
    grid-template-columns: 1fr;
  }
}
label {
  display: flex;
  flex-direction: column;
  gap: 0.2rem;
  margin-bottom: 0.55rem;
  font-size: 0.85rem;
}
label.check {
  flex-direction: row;
  align-items: center;
  gap: 0.45rem;
}
.list {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
}
.row {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 0.15rem 0.5rem;
  text-align: left;
  background: var(--card-bg);
  color: var(--text);
  border: 1px solid var(--border);
  font-weight: 400;
}
.row.active {
  border-color: var(--accent);
  box-shadow: 0 0 0 1px var(--accent);
}
.name {
  font-weight: 600;
  color: var(--text-h);
}
.meta {
  grid-column: 1 / -1;
  font-size: 0.78rem;
  color: var(--muted);
}
.badge {
  font-size: 0.72rem;
  font-weight: 700;
  border-radius: 1rem;
  padding: 0.1rem 0.45rem;
  margin-left: 0.25rem;
}
.badge.critical {
  background: var(--error-bg);
  color: var(--error-fg);
}
.badge.signed {
  background: var(--ok-bg, #dcfce7);
  color: var(--ok-fg, #166534);
}
.badge.urgent {
  background: #fef3c7;
  color: #92400e;
}
.linkrow {
  display: flex;
  gap: 0.5rem;
}
.linkrow input {
  flex: 1;
  min-width: 0;
  font-size: 0.85rem;
}
.transcript {
  max-height: 26rem;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
}
.turn {
  max-width: 85%;
  padding: 0.45rem 0.7rem;
  border-radius: 0.7rem;
  border: 1px solid var(--border);
  font-size: 0.9rem;
}
.turn.patient {
  align-self: flex-end;
  background: var(--accent);
  border-color: var(--accent);
  color: white;
}
.turn.safety {
  border: 2px solid var(--error-fg);
  background: var(--error-bg);
}
.turn .who {
  display: block;
  font-size: 0.68rem;
  font-weight: 600;
  opacity: 0.75;
}
.empty {
  padding: 2rem;
  text-align: center;
}
summary {
  cursor: pointer;
  font-weight: 600;
  color: var(--text-h);
}
</style>
