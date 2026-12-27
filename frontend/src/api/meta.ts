import { apiGet } from './http'

export interface MetaRoleContract {
  default_workbench?: string
  scope_policy?: string
  capability_groups?: unknown
  default_terminal_code?: string
  workstation_type?: string
  allowed_terminal_types?: string[]
  [key: string]: unknown
}

export interface MetaContracts {
  version?: string
  roles?: Record<string, MetaRoleContract>
  role_terminals?: Record<string, unknown>
  scope_policies?: Record<string, unknown>
  terminals?: unknown
  vocabularies?: Record<string, unknown>
  ai_slots?: unknown[]
  [key: string]: unknown
}

let cachedContracts: MetaContracts | null = null
let inflightContracts: Promise<MetaContracts> | null = null

export function clearMetaContractsCache(): void {
  cachedContracts = null
  inflightContracts = null
}

export function fetchMetaContracts(): Promise<MetaContracts> {
  if (cachedContracts) return Promise.resolve(cachedContracts)
  if (!inflightContracts) {
    inflightContracts = apiGet<MetaContracts>('/api/v3/meta/contracts')
      .then((data) => {
        cachedContracts = data
        return data
      })
      .finally(() => {
        inflightContracts = null
      })
  }
  return inflightContracts
}
