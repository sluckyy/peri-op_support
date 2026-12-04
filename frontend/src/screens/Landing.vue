<script setup></script>

<template>
  <main class="landing">
    <header>
      <h1>Pre-operative assessment assistant</h1>
      <p class="hint">
        Demo of a conversational pre-op questionnaire: the patient talks to an AI assistant,
        clinicians see a structured summary. <strong>Demo only: do not use real patient information.</strong>
      </p>
    </header>
    <div class="choices">
      <a class="choice card" href="/patient">
        <span class="icon" aria-hidden="true">🎤</span>
        <strong>I'm a patient</strong>
        <span>Answer your pre-operative questions by talking or typing. Works on your phone.</span>
      </a>
      <a class="choice card" href="/staff">
        <span class="icon" aria-hidden="true">🩺</span>
        <strong>I'm a clinician</strong>
        <span>Invite patients, watch interviews come in, review summaries and alerts.</span>
      </a>
    </div>
    <p class="hint engine-link"><a href="/engine">Engine view</a> (everything on one page, for developers)</p>
  </main>
</template>

<style scoped>
.landing {
  max-width: 46rem;
}
.choices {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(16rem, 1fr));
  gap: 1rem;
  margin: 1.5rem 0;
}
.choice {
  display: flex;
  flex-direction: column;
  gap: 0.4rem;
  text-decoration: none;
  color: inherit;
  transition: border-color 0.15s, transform 0.15s;
}
.choice:hover {
  border-color: var(--accent);
  transform: translateY(-2px);
}
.choice strong {
  font-size: 1.2rem;
  color: var(--text-h);
}
.icon {
  font-size: 2rem;
}
.engine-link {
  text-align: center;
}
</style>
