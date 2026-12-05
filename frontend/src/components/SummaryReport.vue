<script setup>
// Print layout of the pre-op summary ("Print / save as PDF"): everything
// expanded, patients' own words next to each finding, the sign-off on
// top. Rendered only while printing, outside the app (see style.css).
const props = defineProps({ summary: { type: Object, required: true } })

function when(iso) {
  return new Date(iso.endsWith('Z') || iso.includes('+') ? iso : iso + 'Z').toLocaleString()
}
function words(f) {
  return f.sources
    .filter((s) => s.speaker === 'PATIENT')
    .map((s) => `“${s.said}”`)
    .join(' · ')
}
const reviewed = props.summary.review_status === 'CLINICIAN_REVIEWED'
const changed = props.summary.review_status === 'CHANGED_SINCE_REVIEW'
</script>

<template>
  <article class="report">
    <header>
      <h1>Pre-operative assessment summary</h1>
      <table class="meta">
        <tr><th>Patient reference</th><td>{{ summary.subject_ref }}</td></tr>
        <tr><th>Assessment</th><td>{{ summary.session_id }} · {{ summary.session_status.toLowerCase() }}</td></tr>
        <tr><th>Generated</th><td>{{ when(summary.generated_at) }}</td></tr>
      </table>
    </header>

    <section class="signoff" :class="{ ok: reviewed, warn: !reviewed }">
      <template v-if="summary.review">
        <strong>{{ reviewed ? 'Reviewed by a clinician' : 'Changed since clinician review' }}</strong>
        — {{ summary.review.reviewed_by }}, {{ when(summary.review.reviewed_at) }}
        <p v-if="summary.review.note">Note: {{ summary.review.note }}</p>
        <p v-if="changed">New information has arrived since this review; it has not been reviewed.</p>
      </template>
      <template v-else>
        <strong>NOT REVIEWED BY A CLINICIAN.</strong>
        Gathered by an AI-assisted interview; findings are patient-reported unless marked otherwise.
      </template>
    </section>

    <p class="counts">
      {{ summary.counts.answered }} answered · {{ summary.counts.positives }} positive ·
      {{ summary.counts.negatives }} denied · {{ summary.counts.unsure }} unsure ·
      {{ summary.counts.conflicting }} conflicting · {{ summary.counts.unanswered_mandatory }} mandatory unanswered
    </p>

    <h2>Needs attention</h2>
    <p v-if="!summary.attention.length">Nothing flagged.</p>
    <ul v-else class="attention">
      <li v-for="(a, i) in summary.attention" :key="i">
        <strong>[{{ a.severity }}] {{ a.title }}</strong> — {{ a.detail }}
        <div v-for="s in a.sources" :key="s.assertion_id" class="src">
          {{ s.speaker === 'PATIENT' ? `Patient: “${s.said}”` : `${s.source_type}: ${s.answer}` }}
          {{ s.value ? `(${s.value})` : '' }}
        </div>
      </li>
    </ul>

    <template v-if="summary.review_flags.length">
      <h2>Flagged for review</h2>
      <ul>
        <li v-for="f in summary.review_flags" :key="f.task_id"><strong>{{ f.title }}</strong> — {{ f.detail }}</li>
      </ul>
    </template>

    <h2>Safety-critical findings</h2>
    <p v-if="!summary.safety_findings.length">None reported.</p>
    <ul v-else>
      <li v-for="f in summary.safety_findings" :key="f.concept_id">
        <strong>{{ f.concept }}:</strong> {{ f.answer }} <em>({{ f.verification }})</em>
      </li>
    </ul>

    <h2>By system</h2>
    <section v-for="d in summary.domains" :key="d.domain" class="domain">
      <h3>{{ d.domain }}</h3>
      <ul>
        <li v-for="f in [...d.conflicting, ...d.positives, ...d.unsure]" :key="f.concept_id">
          <strong>{{ f.concept }}:</strong> {{ f.answer }}<template v-if="f.detail"> — {{ f.detail }}</template>
          <em> ({{ f.verification }})</em>
          <div v-if="words(f)" class="src">{{ words(f) }}</div>
        </li>
      </ul>
      <p v-if="d.negatives.length" class="denies"><em>Denies:</em> {{ d.negatives.map((f) => f.concept).join(', ') }}</p>
    </section>

    <template v-if="summary.unanswered_mandatory.length">
      <h2>Mandatory questions not yet answered ({{ summary.unanswered_mandatory.length }})</h2>
      <p class="small">{{ summary.unanswered_mandatory.map((u) => u.concept).join(', ') }}</p>
    </template>

    <footer>
      AI-assisted pre-operative interview. Patient-reported unless marked otherwise; the AI never decides
      fitness for surgery. Demo system — not for clinical use.
    </footer>
  </article>
</template>

<style scoped>
.report {
  font: 10.5pt/1.4 system-ui, -apple-system, 'Segoe UI', sans-serif;
  color: #000;
  background: #fff;
}
h1 {
  font-size: 16pt;
  margin: 0 0 0.4rem;
}
h2 {
  font-size: 12pt;
  margin: 1rem 0 0.3rem;
  border-bottom: 1px solid #999;
  break-after: avoid;
}
h3 {
  font-size: 10.5pt;
  margin: 0.6rem 0 0.15rem;
  break-after: avoid;
}
.meta th {
  text-align: left;
  padding-right: 1rem;
  font-weight: 600;
}
.signoff {
  border: 2px solid #b45309;
  padding: 0.5rem 0.7rem;
  margin: 0.8rem 0;
}
.signoff.ok {
  border-color: #15803d;
}
.signoff p {
  margin: 0.25rem 0 0;
}
ul {
  margin: 0;
  padding-left: 1.1rem;
}
li {
  break-inside: avoid;
  margin-bottom: 0.15rem;
}
.src {
  color: #444;
  font-size: 9.5pt;
}
.counts,
.small,
.denies {
  font-size: 9.5pt;
  color: #333;
}
footer {
  margin-top: 1.2rem;
  padding-top: 0.4rem;
  border-top: 1px solid #999;
  font-size: 8.5pt;
  color: #444;
}
</style>
