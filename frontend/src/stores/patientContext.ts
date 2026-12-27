import { defineStore } from 'pinia'
import {
  fetchPatientContext,
  type PatientContextSnapshot,
} from '@/api/patientContext'
import { errorMessage } from '@/utils/format'

export interface PatientContextTarget {
  encounterId?: string
  patientId?: string
}

let requestToken = 0

export const usePatientContextStore = defineStore('patientContext', {
  state: () => ({
    current: null as PatientContextSnapshot | null,
    activeEncounterId: '',
    activePatientId: '',
    loading: false,
    error: '',
    contextEpoch: 0,
  }),
  getters: {
    isLocked(state): boolean {
      return (
        !state.loading
        && Boolean(state.current)
        && Boolean(state.activeEncounterId || state.activePatientId)
      )
    },
    patient(state) {
      return state.current?.patient ?? null
    },
    encounter(state) {
      return state.current?.encounter ?? null
    },
    alerts(state) {
      return state.current?.alerts ?? null
    },
    workflow(state) {
      return state.current?.workflow ?? null
    },
    scope(state) {
      return state.current?.scope ?? null
    },
    minimalScope(state): boolean {
      return state.current?.scope?.minimal === true
    },
  },
  actions: {
    async selectPatient(target: PatientContextTarget) {
      const encounterId = String(target?.encounterId || '').trim()
      const patientId = String(target?.patientId || '').trim()
      if (!encounterId && !patientId) {
        this.clearContext()
        return null
      }
      const sameTarget = Boolean(this.current)
        && (!encounterId || encounterId === this.activeEncounterId)
        && (!patientId || patientId === this.activePatientId)
        && Boolean(this.activeEncounterId || this.activePatientId)
      this.activeEncounterId = encounterId
      this.activePatientId = patientId
      this.error = ''
      this.loading = true
      if (!sameTarget) {
        this.current = null
        this.contextEpoch += 1
      }
      const token = ++requestToken
      try {
        const snapshot = await fetchPatientContext({
          encounterId: encounterId || undefined,
          patientId: patientId || undefined,
        })
        if (token !== requestToken) return null
        this.current = snapshot
        this.activeEncounterId = String(snapshot.encounter?.encounter_id || encounterId)
        this.activePatientId = String(snapshot.patient?.patient_id || patientId)
        return snapshot
      } catch (err) {
        if (token === requestToken) {
          this.current = null
          this.error = errorMessage(err)
        }
        return null
      } finally {
        if (token === requestToken) this.loading = false
      }
    },

    async refreshCurrent() {
      const encounterId = this.activeEncounterId
      const patientId = this.activePatientId
      if (!encounterId && !patientId) return null
      const token = ++requestToken
      this.loading = true
      this.error = ''
      try {
        const snapshot = await fetchPatientContext({
          encounterId: encounterId || undefined,
          patientId: patientId || undefined,
        })
        if (token !== requestToken) return null
        this.current = snapshot
        this.activeEncounterId = String(snapshot.encounter?.encounter_id || encounterId)
        this.activePatientId = String(snapshot.patient?.patient_id || patientId)
        return snapshot
      } catch (err) {
        if (token === requestToken) this.error = errorMessage(err)
        return null
      } finally {
        if (token === requestToken) this.loading = false
      }
    },

    clearContext() {
      if (this.current || this.activeEncounterId || this.activePatientId || this.loading) {
        this.contextEpoch += 1
      }
      requestToken += 1
      this.current = null
      this.activeEncounterId = ''
      this.activePatientId = ''
      this.loading = false
      this.error = ''
    },
  },
})
