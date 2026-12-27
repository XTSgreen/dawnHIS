import { createApp } from 'vue'
import { createPinia } from 'pinia'
import './style.css'
import App from './App.vue'
import router from './router'
import { registerElementPlus } from './plugins/elementPlus'
import { setUnauthorizedHandler } from './api/http'
import { useSessionStore } from './stores/session'

const app = createApp(App)
app.use(createPinia())
app.use(router)
registerElementPlus(app)

const session = useSessionStore()
setUnauthorizedHandler(() => {
  const current = router.currentRoute.value
  session.clearSession()
  if (current.name !== 'login') {
    const query = current.meta.publicOnly ? undefined : { returnUrl: current.fullPath }
    void router.replace({ name: 'login', query })
  }
})

app.mount('#app')
