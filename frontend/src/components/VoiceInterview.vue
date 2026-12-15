<script setup>
import { computed, nextTick, onBeforeUnmount, ref } from 'vue'
import { api, formatApiError } from '../api.js'

const props = defineProps({
  sessionId: { type: String, required: true },
  // The patient's own screen: bigger touch targets, taller conversation.
  patient: { type: Boolean, default: false },
})
const emit = defineEmits(['answered', 'unavailable'])

const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition
const canListen = Boolean(Recognition)
const canSpeak = 'speechSynthesis' in window
// iPhone/iPad (every browser there is Safari underneath): the microphone
// and speech only start from a tap, never automatically, and only Safari
// itself can listen -- not Chrome on iPhone or in-app browsers (WhatsApp,
// Messages, email...).
const isIOS = /iP(hone|ad|od)/.test(navigator.userAgent) ||
  (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
const isOtherIOSBrowser = /CriOS|FxiOS|EdgiOS/.test(navigator.userAgent) // Chrome, Firefox, Edge on iPhone

// idle | thinking | speaking | listening | done | unavailable
const status = ref('idle')
const started = ref(false)
const voiceOn = ref(canSpeak)
const messages = ref([])
const current = ref(null)
const caption = ref('')
const typed = ref('')
const error = ref(null)
const safetyMessage = ref(null)
const pendingNext = ref(null)
const progress = ref(null)
const log = ref(null)
// Said instead of an answer: re-ask the previous question.
const GO_BACK = /^(please )?(go back|change (my )?(last |previous )?answer|i want to change (my )?(last |previous )?answer|that'?s (wrong|not right)|i made a mistake)\b/i
const canGoBack = computed(() => Boolean(current.value) && messages.value.some((m) => m.from === 'patient'))

let recognition = null
// Listening has to be started by a tap (iPhone always; elsewhere after the
// browser refused an automatic start): show "Tap 🎤 to answer" instead.
const tapToTalk = ref(isIOS)

const statusText = computed(() => ({
  thinking: 'Thinking…',
  paused: 'Paused — please read the safety message above.',
  speaking: 'Speaking…',
  listening: 'Listening… go ahead and answer',
  idle: current.value && voiceOn.value && canListen && tapToTalk.value ? 'Tap 🎤 Speak to answer' : '',
  done: 'Interview finished.',
  unavailable: 'AI interviewer unavailable — use the manual form below.',
}[status.value] ?? ''))

function addMessage(from, text) {
  messages.value.push({ from, text })
  nextTick(() => { if (log.value) log.value.scrollTop = log.value.scrollHeight })
}

// The most natural-sounding English voice the browser has: neural/online
// voices (Edge "… Online (Natural)", Chrome "Google UK English …", Safari
// "Premium"/"Enhanced") beat the robotic local ones; Australian, then
// British, accents preferred among equals.
let chosenVoice = null
function voiceScore(v) {
  if (!v.lang?.toLowerCase().startsWith('en')) return -1
  let quality = 0
  if (/natural|neural|premium|enhanced/i.test(v.name)) quality += 3
  if (/online/i.test(v.name)) quality += 2
  if (/google/i.test(v.name)) quality += 2
  const lang = v.lang.replace('_', '-').toLowerCase()
  const accent = lang === 'en-au' ? 3 : lang === 'en-gb' ? 2 : 1
  return quality * 10 + accent
}
function pickVoice() {
  if (chosenVoice) return chosenVoice
  const best = window.speechSynthesis.getVoices()
    .map((v) => [voiceScore(v), v])
    .filter(([score]) => score >= 0)
    .sort((a, b) => b[0] - a[0])[0]
  chosenVoice = best ? best[1] : null
  return chosenVoice
}
if (canSpeak) {
  // Voices load asynchronously in Chrome; re-pick once they arrive.
  window.speechSynthesis.addEventListener?.('voiceschanged', () => { chosenVoice = null })
}

// Said the moment an answer is sent, so there's no dead air while the
// answer is recorded. Deliberately neutral: the answer may still turn out
// to need repeating.
const ACKS = ['Okay.', 'Right.', 'Mm-hm.', 'Okay, thank you.', 'Right, thanks.']
let lastAck = -1
function acknowledge() {
  if (!voiceOn.value || !canSpeak) return
  let i = Math.floor(Math.random() * ACKS.length)
  if (i === lastAck) i = (i + 1) % ACKS.length
  lastAck = i
  window.speechSynthesis.cancel()
  const utterance = new SpeechSynthesisUtterance(ACKS[i])
  const voice = pickVoice()
  if (voice) utterance.voice = voice
  window.speechSynthesis.speak(utterance)
}

function speak(text) {
  return new Promise((resolve) => {
    if (!voiceOn.value || !canSpeak) return resolve()
    window.speechSynthesis.cancel()
    const utterance = new SpeechSynthesisUtterance(text)
    const voice = pickVoice()
    if (voice) utterance.voice = voice
    utterance.rate = 1
    // Some phones never report the end of speech they refused to play:
    // don't wait longer than the words could take.
    const fallback = setTimeout(resolve, 4000 + text.split(/\s+/).length * 600)
    const done = () => {
      clearTimeout(fallback)
      resolve()
    }
    utterance.onend = done
    utterance.onerror = done
    status.value = 'speaking'
    window.speechSynthesis.speak(utterance)
  })
}

function stopListening() {
  if (recognition) {
    recognition.onend = null
    recognition.abort()
    recognition = null
  }
  caption.value = ''
}

const MIC_HELP = {
  'not-allowed': isIOS
    ? 'The microphone is blocked for this site. In Safari tap aA → Website Settings → Microphone → Allow (or Settings → Apps → Safari → Microphone), then tap 🎤 again.'
    : 'The microphone is blocked for this site. Tap the lock icon next to the address → Permissions → Microphone → Allow, then tap 🎤 again.',
  'service-not-allowed': isIOS
    ? "Safari couldn't use your iPhone's speech recognition. It needs Siri switched on (Settings → Siri, or Apple Intelligence & Siri), not only Dictation, and Siri & Dictation allowed in Screen Time. Meanwhile, type your answer or tap the 🎤 on your keyboard to dictate it."
    : "This browser's speech recognition is turned off. Check its microphone and speech settings, then tap 🎤 again.",
  'audio-capture': 'No microphone was found. Check that one is connected and not in use by another app.',
  network: 'Speech recognition needs an internet connection. Check your connection and tap 🎤 again.',
}

function listen({ tapped = false } = {}) {
  if (!canListen || !voiceOn.value || !current.value) {
    status.value = 'idle'
    return
  }
  if (tapToTalk.value && !tapped) {
    status.value = 'idle' // waits for a tap on 🎤
    return
  }
  stopListening()
  let finalText = ''
  let interimText = ''
  let confidence = null
  recognition = new Recognition()
  recognition.lang = 'en-AU'
  recognition.interimResults = true
  recognition.continuous = false
  recognition.maxAlternatives = 1
  recognition.onresult = (event) => {
    let interim = ''
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const result = event.results[i]
      if (result.isFinal) {
        finalText += result[0].transcript
        confidence = result[0].confidence || null
      } else {
        interim += result[0].transcript
      }
    }
    interimText = interim
    caption.value = (finalText + ' ' + interim).trim()
  }
  recognition.onerror = (event) => {
    if (event.error === 'no-speech' || event.error === 'aborted') return
    if (!tapped && (event.error === 'not-allowed' || event.error === 'service-not-allowed')) {
      // The browser wouldn't start the microphone by itself: ask for a tap.
      tapToTalk.value = true
      return
    }
    error.value = MIC_HELP[event.error] ?? `Voice input stopped (${event.error}). Tap 🎤 to try again, or type your answer.`
    // Safari doesn't always follow an error with "end": don't stay on "Listening…".
    if (recognition) {
      recognition.onend = null
      try { recognition.abort() } catch (e) { /* already stopped */ }
      recognition = null
    }
    caption.value = ''
    status.value = 'idle'
  }
  recognition.onend = () => {
    recognition = null
    caption.value = ''
    // Safari often never marks a result as final: use what it heard.
    const text = (finalText || interimText).trim()
    if (text) {
      submit(text, 'VOICE', confidence)
    } else if (status.value === 'listening') {
      status.value = 'idle'
    }
  }
  status.value = 'listening'
  try {
    recognition.start()
  } catch (e) {
    recognition = null
    tapToTalk.value = true
    status.value = 'idle'
  }
}

let presented = 0

async function present(question) {
  const token = ++presented
  current.value = question
  if (question.progress) progress.value = question.progress
  addMessage('agent', question.question)
  if (voiceOn.value && canSpeak) {
    await speak(question.question)
    // Speech was cut short by a typed answer, the mic button or End.
    if (token !== presented || status.value !== 'speaking') return
  }
  if (voiceOn.value && canListen) listen()
  else status.value = 'idle'
}

function handleError(e) {
  stopListening()
  if (e?.status === 503) {
    status.value = 'unavailable'
    emit('unavailable')
  } else {
    status.value = 'idle'
    error.value = formatApiError(e)
  }
}

// iPhone only lets a page speak once it has spoken inside a tap: say
// nothing, right now, while we still have the tap.
function unlockSpeech() {
  if (!canSpeak || !voiceOn.value) return
  try {
    const u = new SpeechSynthesisUtterance(' ')
    u.volume = 0
    window.speechSynthesis.speak(u)
  } catch (e) {
    // not supported -- nothing to unlock
  }
}

async function start() {
  unlockSpeech()
  error.value = null
  started.value = true
  status.value = 'thinking'
  try {
    const resp = await api.interviewNext(props.sessionId, voiceOn.value ? 'VOICE' : 'TEXT')
    if (resp.done) return finish()
    if (resp.resumed) {
      const welcome = "Welcome back. Let's carry on where we left off."
      addMessage('agent', welcome)
      await speak(welcome)
    }
    await present(resp.next)
  } catch (e) {
    handleError(e)
  }
}

async function submit(text, modality, confidence = null) {
  if (!current.value || !text.trim()) return
  if (GO_BACK.test(text.trim()) && canGoBack.value) {
    addMessage('patient', text)
    return goBack()
  }
  error.value = null
  stopListening()
  addMessage('patient', text)
  status.value = 'thinking'
  acknowledge()
  try {
    const resp = await api.interviewAnswer(props.sessionId, {
      action_id: current.value.action_id,
      transcript: text,
      modality,
      stt_confidence: confidence,
    })
    if (resp.recorded) emit('answered')
    if (resp.safety_message) return safetyInterrupt(resp.safety_message, resp.done ? null : resp.next)
    if (resp.done) return finish()
    await present(resp.next)
  } catch (e) {
    handleError(e)
  }
}

async function goBack() {
  if (!current.value) return
  error.value = null
  stopListening()
  if (canSpeak) window.speechSynthesis.cancel()
  status.value = 'thinking'
  try {
    const resp = await api.interviewBack(props.sessionId, {
      action_id: current.value.action_id,
      modality: voiceOn.value ? 'VOICE' : 'TEXT',
    })
    await present(resp.next)
  } catch (e) {
    if (e?.status === 409) {
      status.value = 'idle'
      error.value = "There's no earlier answer to change yet."
    } else {
      handleError(e)
    }
  }
}

// ESC-001: an approved, fixed safety message (never AI-written). The
// interview pauses until the patient chooses to continue.
async function safetyInterrupt(message, next) {
  current.value = null
  pendingNext.value = next
  safetyMessage.value = message
  messages.value.push({ from: 'agent', text: message, safety: true })
  await speak(message)
  status.value = 'paused'
}

async function continueAfterSafety() {
  const next = pendingNext.value
  safetyMessage.value = null
  pendingNext.value = null
  if (next) await present(next)
  else finish()
}

function submitTyped() {
  const text = typed.value.trim()
  if (!text || status.value === 'thinking') return
  typed.value = ''
  if (canSpeak) window.speechSynthesis.cancel()
  submit(text, 'TEXT')
}

function finish() {
  current.value = null
  status.value = 'done'
  const closing = 'That is all the questions for now. Thank you — the care team will review your answers.'
  addMessage('agent', closing)
  speak(closing).then(() => { status.value = 'done' })
}

function endInterview() {
  stopListening()
  if (canSpeak) window.speechSynthesis.cancel()
  current.value = null
  status.value = 'done'
  addMessage('agent', 'Interview paused. You can continue at any time, even after closing this page.')
}

function toggleVoice() {
  voiceOn.value = !voiceOn.value
  if (!voiceOn.value) {
    stopListening()
    if (canSpeak) window.speechSynthesis.cancel()
    if (status.value === 'listening' || status.value === 'speaking') status.value = 'idle'
  }
}

function micClick() {
  if (status.value === 'listening') {
    recognition?.stop()
    return
  }
  if (canSpeak) window.speechSynthesis.cancel()
  error.value = null
  voiceOn.value = true
  listen({ tapped: true })
}

onBeforeUnmount(() => {
  stopListening()
  if (canSpeak) window.speechSynthesis.cancel()
})
</script>

<template>
  <section class="card" :class="{ 'for-patient': patient }">
    <h2>Talk to the pre-op assistant</h2>
    <p class="hint">
      An AI assistant asks your pre-operative questions out loud and listens to your answers.
      It only records what you say against the question it asked — a clinician reviews
      everything. You can also type. <strong>Demo only: do not use real patient information.</strong>
      <span v-if="canListen">
        Speech recognition is done by your browser (in Chrome, audio is sent to Google).
      </span>
    </p>
    <p v-if="isIOS && canSpeak && voiceOn" class="hint">
      Can't hear the questions? On iPhone, Safari's voice is muted in Silent mode even with the volume
      up — turn Silent mode off (side switch, Action button or the bell in Control Centre).
    </p>
    <p v-if="!canListen && isIOS" class="alert alert-block">
      <strong>To answer by voice on iPhone, open this page in Safari.</strong>
      <template v-if="isOtherIOSBrowser">
        Other browsers on iPhone can't listen — copy this page's link and paste it into Safari.
      </template>
      <template v-else>
        If you opened the link from WhatsApp, Messages or email, tap the ⋯ or compass button and choose
        “Open in Safari”.
      </template>
      Or type your answers — you can also tap the 🎤 on your keyboard to dictate them.
    </p>
    <p v-else-if="!canListen" class="hint">
      This browser can't listen, so please type your answers — or use the microphone on your
      keyboard to dictate. Voice answers work in Chrome or Edge, and in Safari on iPhone.
    </p>

    <div v-if="!started" class="controls">
      <button @click="start">Start or continue interview</button>
      <label v-if="canSpeak" class="toggle">
        <input v-model="voiceOn" type="checkbox" /> Speak questions aloud
      </label>
    </div>

    <template v-else>
      <div v-if="safetyMessage" class="safety" role="alert">
        <strong>Important</strong>
        <p>{{ safetyMessage }}</p>
        <button @click="continueAfterSafety">I'm OK — continue the questions</button>
      </div>
      <div v-if="progress" class="progress" aria-label="Interview progress">
        <div class="bar"><span :style="{ width: progress.percent + '%' }"></span></div>
        <small>
          Topic {{ progress.topic_number }} of {{ progress.topic_count }}: {{ progress.topic }}
          · about {{ progress.minutes_left }} min left
        </small>
      </div>
      <div ref="log" class="log" aria-live="polite">
        <div v-for="(m, i) in messages" :key="i" class="bubble" :class="[m.from, { safety: m.safety }]">
          <span class="who">{{ m.from === 'agent' ? 'Assistant' : 'You' }}</span>
          {{ m.text }}
        </div>
        <div v-if="caption" class="bubble patient interim">
          <span class="who">You</span>{{ caption }}
        </div>
      </div>

      <p class="status" :class="status">{{ statusText }}</p>

      <div v-if="current && status !== 'unavailable'" class="answer-row">
        <button
          v-if="canListen"
          class="mic"
          :class="{ live: status === 'listening', nudge: tapToTalk && status === 'idle' }"
          :disabled="status === 'thinking'"
          :aria-label="status === 'listening' ? 'Stop listening' : 'Speak your answer'"
          @click="micClick"
        >
          {{ status === 'listening' ? '■ Stop' : '🎤 Speak' }}
        </button>
        <input
          v-model="typed"
          placeholder="…or type your answer and press Enter"
          :disabled="status === 'thinking'"
          @keyup.enter="submitTyped"
        />
        <button :disabled="status === 'thinking' || !typed.trim()" @click="submitTyped">Send</button>
      </div>

      <div class="controls">
        <button v-if="canGoBack" class="secondary" :disabled="status === 'thinking'" @click="goBack">
          ↩ Change my last answer
        </button>
        <button v-if="current" class="secondary" @click="endInterview">Pause</button>
        <button v-else-if="status === 'done'" class="secondary" @click="start">Continue</button>
        <button v-if="canSpeak" class="secondary" @click="toggleVoice">
          Voice: {{ voiceOn ? 'on' : 'off' }}
        </button>
      </div>
    </template>

    <p v-if="error" class="alert alert-error">{{ error }}</p>
  </section>
</template>

<style scoped>
.for-patient .log {
  max-height: 55vh;
}
.for-patient .bubble {
  font-size: 1.05rem;
}
.for-patient .mic {
  font-size: 1.15rem;
  padding: 0.85rem 1.3rem;
}
.for-patient .answer-row input {
  font-size: 1.05rem;
  padding: 0.65rem;
}
.for-patient .controls button {
  padding: 0.65rem 1rem;
}
.progress {
  margin: 0.3rem 0 0.5rem;
}
.progress .bar {
  height: 0.45rem;
  border-radius: 1rem;
  background: var(--border);
  overflow: hidden;
}
.progress .bar span {
  display: block;
  height: 100%;
  background: var(--accent);
  transition: width 0.4s ease;
}
.progress small {
  color: var(--muted);
}
.controls {
  display: flex;
  gap: 0.6rem;
  align-items: center;
  flex-wrap: wrap;
  margin-top: 0.6rem;
}
.toggle {
  font-size: 0.85rem;
  color: var(--muted);
}
.log {
  max-height: 22rem;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 0.5rem;
  padding: 0.5rem 0;
}
.bubble {
  max-width: 80%;
  padding: 0.55rem 0.8rem;
  border-radius: 0.8rem;
  line-height: 1.4;
  border: 1px solid var(--border);
}
.bubble.agent {
  align-self: flex-start;
  background: var(--card-bg);
}
.bubble.patient {
  align-self: flex-end;
  background: var(--accent);
  color: white;
  border-color: var(--accent);
}
.bubble.interim {
  opacity: 0.6;
}
.who {
  display: block;
  font-size: 0.7rem;
  font-weight: 600;
  opacity: 0.75;
  margin-bottom: 0.15rem;
}
.safety {
  border: 2px solid var(--error-fg);
  background: var(--error-bg);
  color: var(--error-fg);
  border-radius: 0.6rem;
  padding: 0.7rem 0.9rem;
  margin: 0.4rem 0;
}
.safety p {
  margin: 0.3rem 0 0.6rem;
  color: var(--text-h);
  font-size: 1.05rem;
}
.bubble.safety {
  border: 2px solid var(--error-fg);
  background: var(--error-bg);
  color: var(--text-h);
}
.status {
  min-height: 1.2rem;
  font-size: 0.85rem;
  color: var(--muted);
}
.status.listening {
  color: var(--accent);
  font-weight: 600;
}
.answer-row {
  display: flex;
  gap: 0.5rem;
  align-items: center;
}
.answer-row input {
  flex: 1;
  min-width: 0;
}
.mic.nudge {
  box-shadow: 0 0 0 0 var(--accent);
  animation: nudge 1.6s ease-out infinite;
}
@keyframes nudge {
  0% {
    box-shadow: 0 0 0 0 color-mix(in srgb, var(--accent) 60%, transparent);
  }
  100% {
    box-shadow: 0 0 0 12px transparent;
  }
}
.mic.live {
  background: #c62828;
  border-color: #c62828;
  color: white;
}
.secondary {
  background: var(--card-bg);
  color: var(--text);
  border: 1px solid var(--border);
}
</style>
