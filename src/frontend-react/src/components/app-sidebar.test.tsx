/**
 * AppSidebar nav gating — the Learning nav item must never disagree with the
 * page it links to (App.test.tsx covers the page half; see its header for
 * why /learning moved off `admin: true`). gateAllowed (auth/pageGates.ts) is
 * NavGroup's filter predicate — the SAME function App.test.tsx exercises
 * against PAGES, here exercised against NAV_PLATFORM instead, so this is
 * testable without rendering the sidebar — this package tests no page
 * components (see FeedbackPanel.test.tsx / LearningPage.test.tsx).
 *
 * Added later: the suite above pins the DATA (NAV_PLATFORM's flags) and the
 * PREDICATE (gateAllowed) but never renders <AppSidebar/>, so a bug in
 * NavGroup's own `items.filter(item => gateAllowed(item, flags))` call — the
 * thing that actually decides what a signed-in user sees — could break and
 * every test above would stay green. The second suite below renders the real
 * component, table-driven over every nav item x every role, so the DOM output
 * itself is what gets checked, not just the data feeding it.
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('@/auth/AuthContext', () => ({ useAuth: vi.fn() }))
vi.mock('@/components/history/RunGroupsContext', () => ({ useRunGroups: vi.fn() }))

import { useAuth } from '@/auth/AuthContext'
import { useRunGroups } from '@/components/history/RunGroupsContext'
import { SidebarProvider } from '@/components/ui/sidebar'
import { AppSidebar, NAV_PLATFORM } from './app-sidebar'
import { gateAllowed, type Gate, type GateFlags } from '@/auth/pageGates'

const learningItem = NAV_PLATFORM.find(i => i.url === '/learning')!

describe('the Learning NAV_PLATFORM entry', () => {
  it('gates on viewLearning, not admin', () => {
    expect(learningItem.viewLearning).toBe(true)
    expect(learningItem.admin).toBe(false)
  })
})

describe('gateAllowed for the Learning nav item', () => {
  it('is shown for an org admin: can_view_learning true, role user', () => {
    expect(gateAllowed(learningItem, { isAdmin: false, isOrgAdmin: false, canViewLearning: true })).toBe(true)
  })

  it('is hidden when can_view_learning is false, role user', () => {
    expect(gateAllowed(learningItem, { isAdmin: false, isOrgAdmin: false, canViewLearning: false })).toBe(false)
  })

  it('is still shown for a platform admin (no regression)', () => {
    expect(gateAllowed(learningItem, { isAdmin: true, isOrgAdmin: false, canViewLearning: true })).toBe(true)
  })
})

const mockUseAuth = vi.mocked(useAuth)
const mockUseRunGroups = vi.mocked(useRunGroups)

/** Shows where the router is, so a navigation the sidebar makes is visible. */
function WhereAmI() {
  return <span data-testid="where">{useLocation().pathname}</span>
}

function renderSidebar(
  flags: GateFlags,
  runGroups: Partial<ReturnType<typeof useRunGroups>> = {},
  path = '/',
  auth: Partial<ReturnType<typeof useAuth>> = {},
) {
  mockUseAuth.mockReturnValue({
    isAdmin: flags.isAdmin, isOrgAdmin: flags.isOrgAdmin, canViewLearning: flags.canViewLearning,
    user: null, loading: false, isAuthenticated: true, status: 'active',
    login: vi.fn(), signup: vi.fn(), loginWithToken: vi.fn(), logout: vi.fn(), logoutAll: vi.fn(),
    ...auth,
  } as unknown as ReturnType<typeof useAuth>)
  mockUseRunGroups.mockReturnValue({
    groups: [], ungroupedCount: 0, error: '', loaded: true,
    refresh: vi.fn(), createGroup: vi.fn(), renameGroup: vi.fn(), deleteGroup: vi.fn(), assignRuns: vi.fn(),
    groupFilter: null, setGroupFilter: vi.fn(),
    ...runGroups,
  } as unknown as ReturnType<typeof useRunGroups>)
  return render(
    <MemoryRouter initialEntries={[path]}>
      <SidebarProvider>
        <AppSidebar />
      </SidebarProvider>
      <WhereAmI />
    </MemoryRouter>,
  )
}

const PLAIN: GateFlags = { isAdmin: false, isOrgAdmin: false, canViewLearning: false }
const ADMIN: GateFlags = { isAdmin: true, isOrgAdmin: false, canViewLearning: false }
const ORG_ADMIN: GateFlags = { isAdmin: false, isOrgAdmin: true, canViewLearning: false }
const LEARNING_VIEWER: GateFlags = { isAdmin: false, isOrgAdmin: false, canViewLearning: true }

const ROLES: Array<{ name: string; flags: GateFlags }> = [
  { name: 'plain user', flags: PLAIN },
  { name: 'platform admin', flags: ADMIN },
  { name: 'org admin', flags: ORG_ADMIN },
  { name: 'learning viewer', flags: LEARNING_VIEWER },
]

// Hand-pinned, not read off NAV_PLATFORM/NAV_WORKSPACE (the table under
// test) — reading expectations back from that same table would make a
// weakened gate invisible: drop `admin: true` from an entry and a test that
// re-derives its expectation from that same entry "passes" the weakened
// version too. Same reasoning as App.test.tsx's PAGE_CASES.
const NAV_CASES: Array<{ title: string; gate: Gate }> = [
  { title: 'Generate', gate: {} },
  { title: 'Tests', gate: {} },
  { title: 'Activity', gate: {} },
  { title: 'Metrics', gate: { admin: true } },
  { title: 'Learning', gate: { viewLearning: true } },
  { title: 'Access', gate: { admin: true } },
  { title: 'Team', gate: { orgAdmin: true } },
  { title: 'Secrets', gate: {} },
  { title: 'Settings', gate: { admin: true } },
]

describe('AppSidebar — every nav item x every role, rendered for real', () => {
  beforeEach(() => {
    // SidebarProvider's useIsMobile() reads window.matchMedia in a useEffect,
    // and the footer's real <BuildBadge/> fetches /api/health in another —
    // both run on every render below, so both need a working stub or the
    // mount throws/hits the network. Re-installed every test: this block's
    // own afterEach(vi.resetAllMocks) strips whatever vi.fn() implementation
    // was installed here (see app-header.test.tsx's identical note on
    // matchMedia; build-badge.test.tsx is the equivalent note for fetch).
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }))
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }))
  })
  afterEach(() => { vi.unstubAllGlobals(); vi.resetAllMocks() })

  for (const { title, gate } of NAV_CASES) {
    describe(title, () => {
      for (const { name, flags } of ROLES) {
        const expected = gateAllowed(gate, flags)
        it(`is ${expected ? 'shown' : 'hidden'} for a ${name}`, () => {
          renderSidebar(flags)

          if (expected) {
            expect(screen.getByText(title)).toBeInTheDocument()
          } else {
            expect(screen.queryByText(title)).not.toBeInTheDocument()
          }
        })
      }
    })
  }
})

describe('AppSidebar — the folder quick-access lists on Tests and Activity', () => {
  beforeEach(() => {
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }))
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }))
  })
  afterEach(() => { vi.unstubAllGlobals(); vi.resetAllMocks() })

  // Both entries carry a folder list now, so each is opened within its own
  // entry rather than by a title two buttons share.
  const entry = (title: string) => screen.getByText(title).closest('li')!
  const openList = (title: string) =>
    fireEvent.click(within(entry(title)).getByTitle('Show groups'))

  const TWO_FOLDERS = [
    { group_id: 'g-1', name: 'Checkout', created_by: 'u1', run_count: 2, test_count: 1 },
    { group_id: 'g-2', name: 'Regression', created_by: 'u1', run_count: 5, test_count: 3 },
  ]

  it('stays collapsed until the chevron is clicked', () => {
    renderSidebar(PLAIN, { loaded: false })

    expect(screen.queryByText(/Loading groups/)).not.toBeInTheDocument()

    openList('Activity')

    expect(screen.getByText(/Loading groups/)).toBeInTheDocument()
  })

  it('lists each group by name, and clicking one sets the filter to ITS id', () => {
    const setGroupFilter = vi.fn()
    renderSidebar(PLAIN, { loaded: true, error: '', groups: TWO_FOLDERS, setGroupFilter })
    openList('Activity')

    fireEvent.click(within(entry('Activity')).getByText('Checkout'))

    expect(setGroupFilter).toHaveBeenCalledWith('g-1')
    expect(setGroupFilter).not.toHaveBeenCalledWith('g-2')
  })

  it('counts each folder’s TESTS under Tests and its RUNS under Activity', () => {
    renderSidebar(PLAIN, { loaded: true, error: '', groups: TWO_FOLDERS })
    openList('Tests')
    openList('Activity')

    const checkoutUnder = (title: string) =>
      within(entry(title)).getByText('Checkout').closest('button')!.textContent
    expect(checkoutUnder('Tests')).toContain('1')
    expect(checkoutUnder('Tests')).not.toContain('2')
    expect(checkoutUnder('Activity')).toContain('2')
  })

  it('takes a folder picked under Tests to the Tests page', () => {
    const setGroupFilter = vi.fn()
    renderSidebar(PLAIN, { loaded: true, error: '', groups: TWO_FOLDERS, setGroupFilter }, '/history')
    openList('Tests')

    fireEvent.click(within(entry('Tests')).getByText('Regression'))

    expect(setGroupFilter).toHaveBeenCalledWith('g-2')
    expect(screen.getByTestId('where').textContent).toBe('/tests')
  })

  it('opens only the current page’s list when a folder is chosen', () => {
    // One shared filter drives both lists; revealing it under both would
    // stack two identical lists in the sidebar.
    renderSidebar(PLAIN, { loaded: true, error: '', groups: TWO_FOLDERS, groupFilter: 'g-1' }, '/tests')

    expect(within(entry('Tests')).getByText('Checkout')).toBeInTheDocument()
    expect(within(entry('Activity')).queryByText('Checkout')).not.toBeInTheDocument()
  })

  it('shows the load error instead of a false "no groups" empty state', () => {
    renderSidebar(PLAIN, { loaded: true, error: 'network down', groups: [] })
    openList('Activity')

    expect(screen.getByText(/Couldn.t load groups — network down/)).toBeInTheDocument()
    expect(screen.queryByText(/No groups yet/)).not.toBeInTheDocument()
  })

  it('says "No groups yet" only once loading finished AND the list is truly empty', () => {
    renderSidebar(PLAIN, { loaded: true, error: '', groups: [] })
    openList('Activity')
    openList('Tests')

    // Each names its own page — both pages create folders.
    expect(within(entry('Activity')).getByText(/No groups yet — create one on Activity/)).toBeInTheDocument()
    expect(within(entry('Tests')).getByText(/No groups yet — create one on Tests/)).toBeInTheDocument()
  })
})

describe('AppSidebar — on a phone the menu closes after a choice', () => {
  const DESKTOP = window.innerWidth
  beforeEach(() => {
    window.innerWidth = 390
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: true, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }))
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }))
  })
  afterEach(() => { window.innerWidth = DESKTOP; vi.unstubAllGlobals(); vi.resetAllMocks() })

  const FOLDER = { group_id: 'g-1', name: 'Checkout', created_by: 'u1', run_count: 2, test_count: 1 }

  /** The provider's own shortcut: the sheet is closed until something opens it. */
  async function openMenu() {
    fireEvent.keyDown(window, { key: 'b', ctrlKey: true })
    return screen.findByRole('dialog')
  }
  const expectClosed = () => waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

  it.each([
    ['another page', 'Generate', '/generate'],
    ['the page already open', 'Activity', '/history'],
  ])('closes on %s', async (_name, title, path) => {
    renderSidebar(PLAIN, {}, '/history')
    const menu = await openMenu()

    fireEvent.click(within(menu).getByText(title))

    await expectClosed()
    expect(screen.getByTestId('where').textContent).toBe(path)
  })

  it.each([
    ['the open page', 'Activity', '/history'],
    ['another page', 'Tests', '/tests'],
  ])('stays open while a list is unfolded, and closes on a group of %s', async (_name, title, path) => {
    const setGroupFilter = vi.fn()
    renderSidebar(PLAIN, { groups: [FOLDER], setGroupFilter }, '/history')
    const menu = await openMenu()

    fireEvent.click(within(within(menu).getByText(title).closest('li')!).getByTitle('Show groups'))
    expect(within(menu).getByText('Checkout')).toBeInTheDocument()

    fireEvent.click(within(menu).getByText('Checkout'))

    await expectClosed()
    expect(setGroupFilter).toHaveBeenCalledWith('g-1')
    expect(screen.getByTestId('where').textContent).toBe(path)
  })
})

describe('AppSidebar — the logo', () => {
  beforeEach(() => {
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }))
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }))
  })
  afterEach(() => { vi.unstubAllGlobals(); vi.resetAllMocks() })

  it('goes home, and lets the index route decide where home is', () => {
    renderSidebar(PLAIN)

    expect(screen.getByText('Mark 1').closest('a')).toHaveAttribute('href', '/')
  })
})

describe('AppSidebar — Sign out of all devices', () => {
  beforeEach(() => {
    window.matchMedia = vi.fn().mockImplementation((query: string) => ({
      matches: false, media: query, onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }))
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false }))
  })
  afterEach(() => { vi.unstubAllGlobals(); vi.resetAllMocks() })

  // Radix opens the user menu on pointerdown, which jsdom needs a typed
  // MouseEvent to deliver (see MoveToGroupMenu.test.tsx for the full reason).
  const openUserMenu = () =>
    fireEvent(screen.getByText('Someone'), new MouseEvent('pointerdown', { bubbles: true, cancelable: true, button: 0 }))
  const USER = { display_name: 'Someone', email: 'someone@test.local' }

  it('shows the failure in place of the hint, stays on the page, and clears it on the next attempt', async () => {
    const logoutAll = vi.fn().mockRejectedValueOnce(new Error('server down')).mockResolvedValueOnce(undefined)
    renderSidebar(PLAIN, {}, '/', { user: USER, logoutAll } as never)
    openUserMenu()

    fireEvent.click(await screen.findByText('Sign out of all devices'))

    expect(await screen.findByText('Could not sign out everywhere: server down')).toBeInTheDocument()
    expect(screen.queryByText('Ends every active session')).not.toBeInTheDocument()
    expect(screen.getByTestId('where').textContent).toBe('/')

    fireEvent.click(screen.getByText('Sign out of all devices'))

    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/login'))
    expect(screen.queryByText(/Could not sign out everywhere/)).not.toBeInTheDocument()
  })

  it('forgets a failure when the menu closes, so a later opening shows the hint again', async () => {
    const logoutAll = vi.fn().mockRejectedValueOnce(new Error('server down'))
    renderSidebar(PLAIN, {}, '/', { user: USER, logoutAll } as never)
    openUserMenu()
    fireEvent.click(await screen.findByText('Sign out of all devices'))
    expect(await screen.findByText('Could not sign out everywhere: server down')).toBeInTheDocument()

    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByText('Sign out of all devices')).not.toBeInTheDocument())

    openUserMenu()

    expect(await screen.findByText('Ends every active session')).toBeInTheDocument()
    expect(screen.queryByText(/Could not sign out everywhere/)).not.toBeInTheDocument()
  })
})
