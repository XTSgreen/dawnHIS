import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import type { Component } from 'vue'
import { useSessionStore } from '@/stores/session'
import { ROLE_CODES, type RoleCode, sanitizeInternalPath } from './access'
import WorkstationShell from '@/shell/WorkstationShell.vue'
import ForbiddenView from '@/views/ForbiddenView.vue'

declare module 'vue-router' {
  interface RouteMeta {
    title: string
    allowedRoles: RoleCode[]
    publicOnly?: boolean
    publicForbidden?: boolean
    section?: string
  }
}

type ViewModule = { default: Component }

function page(
  path: string,
  role: RoleCode,
  section: string,
  title: string,
  loader: () => Promise<ViewModule>,
): RouteRecordRaw {
  return {
    path,
    component: loader,
    meta: { title, section, allowedRoles: [role], publicOnly: false, publicForbidden: true },
  }
}

const roleRoutes: RouteRecordRaw[] = [
  page('/sys-admin/home', 'sys_admin', 'home', 'dawnHIS 系统管理', () => import('@/views/sysadmin/SysAdminView.vue')),
  page('/sys-admin/users', 'sys_admin', 'users', 'dawnHIS 系统管理', () => import('@/views/sysadmin/SysAdminView.vue')),
  page('/sys-admin/terminals', 'sys_admin', 'terminals', 'dawnHIS 系统管理', () => import('@/views/sysadmin/SysAdminView.vue')),

  page('/security-audit/home', 'sec_auditor', 'home', 'dawnHIS 安全审计', () => import('@/views/audit/SecurityAuditView.vue')),
  page('/security-audit/audit', 'sec_auditor', 'audit', 'dawnHIS 安全审计', () => import('@/views/audit/SecurityAuditView.vue')),
  page('/security-audit/chain', 'sec_auditor', 'chain', 'dawnHIS 安全审计', () => import('@/views/audit/SecurityAuditView.vue')),

  page('/cashier/home', 'front_desk', 'home', 'dawnHIS 收费', () => import('@/views/cashier/CashierView.vue')),
  page('/cashier/registration', 'front_desk', 'registration', 'dawnHIS 收费', () => import('@/views/cashier/CashierView.vue')),
  page('/cashier/settlement', 'front_desk', 'settlement', 'dawnHIS 收费', () => import('@/views/cashier/CashierView.vue')),

  page('/opd/home', 'outpatient_doc', 'home', 'dawnHIS 门诊医生', () => import('@/views/opd/OpdDoctorView.vue')),
  page('/opd/clinic', 'outpatient_doc', 'clinic', 'dawnHIS 门诊医生', () => import('@/views/opd/OpdDoctorView.vue')),
  page('/opd/notes', 'outpatient_doc', 'notes', 'dawnHIS 门诊医生', () => import('@/views/opd/OpdDoctorView.vue')),
  page('/opd/orders', 'outpatient_doc', 'orders', 'dawnHIS 门诊医生', () => import('@/views/opd/OpdDoctorView.vue')),

  page('/ipd/home', 'inpatient_doc', 'home', 'dawnHIS 住院医生', () => import('@/views/ipd/IpdDoctorView.vue')),
  page('/ipd/wards', 'inpatient_doc', 'wards', 'dawnHIS 住院医生', () => import('@/views/ipd/IpdDoctorView.vue')),
  page('/ipd/notes', 'inpatient_doc', 'notes', 'dawnHIS 住院医生', () => import('@/views/ipd/IpdDoctorView.vue')),
  page('/ipd/orders', 'inpatient_doc', 'orders', 'dawnHIS 住院医生', () => import('@/views/ipd/IpdDoctorView.vue')),

  page('/nurse/home', 'nurse', 'home', 'dawnHIS 护士站', () => import('@/views/nurse/NurseStationView.vue')),
  page('/nurse/tasks', 'nurse', 'tasks', 'dawnHIS 护士站', () => import('@/views/nurse/NurseStationView.vue')),
  page('/nurse/medication', 'nurse', 'medication', 'dawnHIS 护士站', () => import('@/views/nurse/NurseStationView.vue')),

  page('/pharmacy/home', 'pharmacist', 'home', 'dawnHIS 药房', () => import('@/views/pharmacy/PharmacyView.vue')),
  page('/pharmacy/review', 'pharmacist', 'review', 'dawnHIS 药房', () => import('@/views/pharmacy/PharmacyView.vue')),
  page('/pharmacy/dispense', 'pharmacist', 'dispense', 'dawnHIS 药房', () => import('@/views/pharmacy/PharmacyView.vue')),

  page('/diagnostics/home', 'technician', 'home', 'dawnHIS 医技', () => import('@/views/diagnostics/DiagnosticsView.vue')),
  page('/diagnostics/lis', 'technician', 'lis', 'dawnHIS 医技', () => import('@/views/diagnostics/DiagnosticsView.vue')),
  page('/diagnostics/pacs', 'technician', 'pacs', 'dawnHIS 医技', () => import('@/views/diagnostics/DiagnosticsView.vue')),

  page('/operations/home', 'ops_director', 'home', 'dawnHIS 运营', () => import('@/views/operations/OperationsView.vue')),
  page('/operations/tasks', 'ops_director', 'tasks', 'dawnHIS 运营', () => import('@/views/operations/OperationsView.vue')),
  page('/operations/sla', 'ops_director', 'sla', 'dawnHIS 运营', () => import('@/views/operations/OperationsView.vue')),

  page('/research/home', 'researcher', 'home', 'dawnHIS 科研', () => import('@/views/research/ResearchView.vue')),
  page('/research/cohorts', 'researcher', 'cohorts', 'dawnHIS 科研', () => import('@/views/research/ResearchView.vue')),
  page('/research/timeline', 'researcher', 'timeline', 'dawnHIS 科研', () => import('@/views/research/ResearchView.vue')),
]

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: () => import('@/views/LoginView.vue'),
    meta: { title: 'dawnHIS 登录', allowedRoles: [...ROLE_CODES], publicOnly: true, publicForbidden: false },
  },
  {
    path: '/403',
    name: 'forbidden',
    component: ForbiddenView,
    meta: { title: 'dawnHIS', allowedRoles: [...ROLE_CODES], publicOnly: false, publicForbidden: true },
  },
  {
    path: '/kiosk/register',
    name: 'kiosk',
    component: () => import('@/views/public/KioskRegisterView.vue'),
    meta: { title: 'dawnHIS 挂号机', allowedRoles: [], publicOnly: true, publicForbidden: true },
  },
  {
    path: '/screens/queue',
    name: 'queue-board',
    component: () => import('@/views/public/QueueBoardView.vue'),
    meta: { title: 'dawnHIS 候诊大屏', allowedRoles: [], publicOnly: true, publicForbidden: true },
  },
  {
    path: '/screens/pharmacy',
    name: 'pharmacy-board',
    component: () => import('@/views/public/PharmacyBoardView.vue'),
    meta: { title: 'dawnHIS 取药大屏', allowedRoles: [], publicOnly: true, publicForbidden: true },
  },
  {
    path: '/',
    component: WorkstationShell,
    meta: { title: 'dawnHIS', allowedRoles: [...ROLE_CODES], publicOnly: false, publicForbidden: true },
    children: roleRoutes,
  },
  {
    path: '/:pathMatch(.*)*',
    name: 'not-found',
    component: () => import('@/views/NotFoundView.vue'),
    meta: { title: 'dawnHIS', allowedRoles: [...ROLE_CODES], publicOnly: false, publicForbidden: true },
  },
]

const router = createRouter({
  history: createWebHistory(),
  routes,
})

export function resolvePostLoginTarget(
  raw: unknown,
  role: RoleCode,
  allowedRoutes: string[],
  homeRoute: string,
): string {
  const candidate = sanitizeInternalPath(raw)
  if (!candidate) return homeRoute
  let resolved
  try {
    resolved = router.resolve(candidate)
  } catch {
    return homeRoute
  }
  const meta = resolved.meta
  if (!meta || !Array.isArray(meta.allowedRoles)) return homeRoute
  if (meta.publicOnly === true) return homeRoute
  if (resolved.name === 'forbidden' || resolved.name === 'not-found') return homeRoute
  if (!meta.allowedRoles.includes(role)) return homeRoute
  if (!allowedRoutes.includes(resolved.path)) return homeRoute
  return resolved.fullPath
}

router.beforeEach((to) => {
  const session = useSessionStore()
  const meta = to.meta

  if (!meta || !Array.isArray(meta.allowedRoles)) {
    return session.isAuthenticated ? '/403' : { name: 'login' }
  }
  if (to.path === '/') {
    return session.isAuthenticated ? session.homeRoute : { name: 'login' }
  }

  const publicOnly = meta.publicOnly === true
  if (publicOnly) {
    if (session.isAuthenticated && session.role) {
      if (to.name === 'login') {
        return resolvePostLoginTarget(to.query.returnUrl, session.role, session.allowedRoutes, session.homeRoute)
      }
      return session.homeRoute
    }
    return true
  }

  if (!session.isAuthenticated || !session.role) {
    return { name: 'login', query: { returnUrl: to.fullPath } }
  }
  if (to.name === 'forbidden' || to.name === 'not-found') return true
  if (!meta.allowedRoles.includes(session.role)) return '/403'
  if (!session.allowedRoutes.includes(to.path)) return '/403'
  return true
})

router.afterEach((to) => {
  document.title = typeof to.meta.title === 'string' && to.meta.title ? to.meta.title : 'dawnHIS'
})

export default router
