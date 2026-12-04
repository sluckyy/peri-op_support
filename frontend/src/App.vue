<script setup>
import { computed, onMounted, ref } from 'vue'
import SessionSetup from './components/SessionSetup.vue'
import AssertionForm from './components/AssertionForm.vue'
import VoiceInterview from './components/VoiceInterview.vue'
import SummaryPanel from './components/SummaryPanel.vue'
import ModelLayerPanel from './components/ModelLayerPanel.vue'
import CausalEcdCalculator from './components/CausalEcdCalculator.vue'
import AttentionWorkingSetCalculator from './components/AttentionWorkingSetCalculator.vue'
import AuditTrailPanel from './components/AuditTrailPanel.vue'
import StaffAuthPanel from './components/StaffAuthPanel.vue'
import ClinicalSummaryPanel from './components/ClinicalSummaryPanel.vue'
import { api, clearAuthToken } from './api.js'

const session = ref(null)
const summary = ref(null)
const auditPanel = ref(null)
const clinicalPanel = ref(null)
const staffUsername = ref(null) // non-null once signed in -- see require_auth
const manualOpen = ref(false)
// Conflict-review actions live in the engine panel; never leave one hidden.
const hasOpenReview = computed(() =>
  (summary.value?.conflict_reviews ?? []).some((r) => r.status === 'OPEN'),
)

function reloadStaffPanels() {
  auditPanel.value?.load()
  clinicalPanel.value?.load()
}

// The session lives in the page address (?session=…), so closing the page,
// a reload or a dropped connection doesn't lose the patient's place.
const reopened = ref(false)

function rememberSession(id) {
  const url = new URL(window.location.href)
  if (id) url.searchParams.set('session', id)
  else url.searchParams.delete('session')
  window.history.replaceState(null, '', url)
}

onMounted(async () => {
  const id = new URL(window.location.href).searchParams.get('session')
  if (!id) return
  try {
    const found = await api.getSession(id)
    if (found.status === 'ACTIVE') {
      reopened.value = true
      await onSessionReady(found)
    } else {
      rememberSession(null)
    }
  } catch (e) {
    rememberSession(null) // unknown or malformed id: start fresh
  }
})

function startNewSession() {
  rememberSession(null)
  reopened.value = false
  session.value = null
  summary.value = null
}

async function onSessionReady(activatedSession) {
  rememberSession(activatedSession.session_id)
  session.value = activatedSession
  summary.value = null
  if (staffUsername.value) {
    summary.value = await api.getSummary(activatedSession.session_id)
    reloadStaffPanels()
  }
}

async function onAssertionAdded() {
  // add_assertion_endpoint is patient-facing/unauthenticated and
  // deliberately no longer returns the clinical summary in its
  // response (see AssertionRecordedResponse) -- only fetch it if
  // staff is actually signed in to view it.
  if (staffUsername.value && session.value) {
    summary.value = await api.getSummary(session.value.session_id)
    reloadStaffPanels()
  }
}

async function refreshSummary() {
  summary.value = await api.getSummary(session.value.session_id)
  reloadStaffPanels()
}

function onClosed(newSummary) {
  summary.value = newSummary
  reloadStaffPanels()
}

async function onAuthenticated({ username }) {
  staffUsername.value = username
  if (session.value) {
    summary.value = await api.getSummary(session.value.session_id)
    reloadStaffPanels()
  }
}

async function signOut() {
  try {
    await api.logout()
  } catch (e) {
    // Token already invalid/expired -- signing out locally still proceeds.
  }
  clearAuthToken()
  staffUsername.value = null
  summary.value = null
}
</script>

<template>
  <main>
    <header>
      <p class="hint"><a href="/">← Home</a> · <a href="/patient">Patient screen</a> · <a href="/staff">Clinician dashboard</a></p>
      <h1>Perioperative Conversational AI — deterministic core demo</h1>
      <p class="hint">
        Demo UI over the Phase 1 deterministic core (models, reconciliation,
        gap engine, closure gate) plus the v1.1 Model Layer (§6A), with a
        voice interviewer whose LLM only proposes candidate answers that a
        deterministic validator checks before anything is recorded. Not a
        clinical tool. See the repo README for scope.
      </p>
    </header>

    <section v-if="reopened && session" class="card">
      <h2>1. Session</h2>
      <p>Continuing your session — your answers so far are saved.</p>
      <button class="secondary" @click="startNewSession">Start a new session instead</button>
    </section>
    <SessionSetup v-else @session-ready="onSessionReady" />

    <template v-if="session">
      <VoiceInterview
        :key="session.session_id"
        :session-id="session.session_id"
        @answered="onAssertionAdded"
        @unavailable="manualOpen = true"
      />
      <details class="manual" :open="manualOpen" @toggle="manualOpen = $event.target.open">
        <summary>Manual entry (fallback form)</summary>
        <AssertionForm :session-id="session.session_id" @added="onAssertionAdded" />
      </details>
    </template>

    <StaffAuthPanel v-if="!staffUsername" @authenticated="onAuthenticated" />
    <template v-else>
      <div class="staff-bar">
        Signed in as <strong>{{ staffUsername }}</strong>
        <button class="inline-button" @click="signOut">sign out</button>
      </div>
      <template v-if="session">
        <ClinicalSummaryPanel
          ref="clinicalPanel"
          :key="session.session_id"
          :session-id="session.session_id"
          @changed="refreshSummary"
        />
        <details class="manual" :open="hasOpenReview">
          <summary>Engine detail (raw state, conflict review, close session, Model Layer)</summary>
          <SummaryPanel
            v-if="summary"
            :summary="summary"
            @refresh="refreshSummary"
            @closed="onClosed"
          />
          <ModelLayerPanel
            v-if="summary"
            :session-id="session.session_id"
            :summary="summary"
            @refresh="refreshSummary"
          />
        </details>
        <AuditTrailPanel ref="auditPanel" :session-id="session.session_id" />
      </template>
      <p v-else class="hint">Start a patient session above to view its data here.</p>
    </template>

    <CausalEcdCalculator />
    <AttentionWorkingSetCalculator />
  </main>
</template>

<style scoped>
.staff-bar {
  display: flex;
  align-items: center;
  gap: 0.6rem;
  font-size: 0.85rem;
  color: var(--muted);
  margin-bottom: 0.75rem;
}
.manual {
  margin-bottom: 1rem;
}
.manual > summary {
  cursor: pointer;
  color: var(--muted);
  font-size: 0.9rem;
  margin-bottom: 0.5rem;
}
.inline-button {
  padding: 0.25rem 0.6rem;
  font-size: 0.75rem;
}
</style>
