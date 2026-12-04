<script setup>
import { onMounted, ref } from 'vue'
import VoiceInterview from '../components/VoiceInterview.vue'
import { api, formatApiError } from '../api.js'

// The patient's own screen: a link from the clinic (/patient?session=…)
// or a self-started session. Only the interview -- no clinical state.
const session = ref(null)
const loading = ref(true)
const busy = ref(false)
const error = ref(null)
const rejection = ref(null)
const unavailable = ref(false)
const form = ref({ name: '', age: '' })

function rememberSession(id) {
  const url = new URL(window.location.href)
  url.searchParams.set('session', id)
  window.history.replaceState(null, '', url)
}

onMounted(async () => {
  const id = new URL(window.location.href).searchParams.get('session')
  if (id) {
    try {
      session.value = await api.getSession(id)
    } catch (e) {
      error.value = "We couldn't find that invitation. Please check the link, or start below."
    }
  }
  loading.value = false
})

async function selfStart() {
  busy.value = true
  error.value = null
  rejection.value = null
  try {
    session.value = await api.createSession({
      subject_ref: form.value.name.trim() || 'self-started',
      age_years: form.value.age ? Number(form.value.age) : null,
      age_source: 'self_declared',
    })
    rememberSession(session.value.session_id)
  } catch (e) {
    if (e.status === 422) rejection.value = e.body?.detail?.reasons ?? ['This assessment is not available for you.']
    else error.value = formatApiError(e)
  } finally {
    busy.value = false
  }
}

async function acceptNotice() {
  busy.value = true
  error.value = null
  try {
    await api.acknowledgeNotice(session.value.session_id)
    session.value = await api.activateSession(session.value.session_id)
  } catch (e) {
    error.value = formatApiError(e)
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <main class="patient">
    <header>
      <h1>Before your operation</h1>
      <p class="hint">A few questions about your health, so your care team can plan your anaesthetic and surgery safely.</p>
    </header>

    <p v-if="loading" class="hint">Loading…</p>

    <template v-else-if="!session">
      <section class="card">
        <h2>Start your questions</h2>
        <p>
          It takes around 20–30 minutes. You can pause at any time and carry on later from
          the same link.
        </p>
        <label>Your first name or a nickname <input v-model="form.name" autocomplete="off" /></label>
        <label>Your age <input v-model="form.age" type="number" min="0" inputmode="numeric" /></label>
        <p class="hint"><strong>Demo only: please don't enter real personal details.</strong></p>
        <button class="big" :disabled="busy || !form.age" @click="selfStart">Start</button>
        <div v-if="rejection" class="alert alert-block">
          <strong>This online assessment isn't suitable for you:</strong>
          <ul><li v-for="r in rejection" :key="r">{{ r }}</li></ul>
          Your care team will contact you to arrange your assessment another way.
        </div>
      </section>
    </template>

    <section v-else-if="session.status === 'INITIALISE'" class="card">
      <h2>Before we start</h2>
      <p>
        These questions are asked by an <strong>automated assistant</strong>, not a doctor or nurse.
        Your answers are recorded for your pre-operative assessment and
        <strong>reviewed by your clinical team</strong> before any decision is made.
      </p>
      <p>You can ask to speak to a person at any time. If you feel unwell now, call 000.</p>
      <button class="big" :disabled="busy" @click="acceptNotice">I understand — let's start</button>
    </section>

    <template v-else-if="session.status === 'ACTIVE'">
      <p v-if="unavailable" class="alert alert-block">
        The assistant isn't available right now. Please try again later from the same link,
        or your care team will contact you.
      </p>
      <VoiceInterview :session-id="session.session_id" patient @unavailable="unavailable = true" />
    </template>

    <section v-else class="card">
      <h2>All done</h2>
      <p>This assessment is closed. Thank you — your care team has your answers.</p>
    </section>

    <p v-if="error" class="alert alert-error">{{ error }}</p>
  </main>
</template>

<style scoped>
.patient {
  max-width: 40rem;
}
label {
  display: flex;
  flex-direction: column;
  gap: 0.25rem;
  margin: 0.6rem 0;
  font-size: 0.95rem;
}
input {
  font-size: 1.1rem;
  padding: 0.6rem;
}
.big {
  font-size: 1.1rem;
  padding: 0.8rem 1.4rem;
  width: 100%;
  margin-top: 0.4rem;
}
@media (min-width: 640px) {
  .big {
    width: auto;
  }
}
</style>
