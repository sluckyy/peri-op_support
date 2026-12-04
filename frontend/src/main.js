import { createApp } from 'vue'
import './style.css'
import App from './App.vue'
import Landing from './screens/Landing.vue'
import PatientScreen from './screens/PatientScreen.vue'
import StaffScreen from './screens/StaffScreen.vue'

// One page, three screens chosen by path (the server returns this page
// for any of them): the patient's interview, the clinician dashboard,
// and the original all-in-one engine view.
const path = window.location.pathname.replace(/\/+$/, '') || '/'
const params = new URLSearchParams(window.location.search)
if (path === '/' && params.get('session')) {
  // Links shared before the screens were split went to /?session=…
  window.location.replace('/patient' + window.location.search)
}
const screens = { '/patient': PatientScreen, '/staff': StaffScreen, '/engine': App }
createApp(screens[path] ?? Landing).mount('#app')
