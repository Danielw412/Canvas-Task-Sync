import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { SWRConfig } from 'swr'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { OverviewResponse, RunDetail } from '../types'
import { AppShell } from '../components/AppShell'
import CoursesPage from './CoursesPage'
import OverviewPage from './OverviewPage'
import RunDetailPage from './RunDetailPage'
import RunsPage from './RunsPage'
import SchedulesPage from './SchedulesPage'
import SettingsPage from './SettingsPage'

const { toast } = vi.hoisted(() => ({ toast: vi.fn() }))
vi.mock('../components/AppContext', () => ({
  useApp: () => ({ selectedCourseId: 'spanish', setSelectedCourseId: vi.fn(), toast }),
}))

const overview: OverviewResponse = {
  selected_course_id: 'spanish',
  courses: [{
    id: 'spanish',
    readiness: 'healthy',
    readiness_message: 'Ready',
    settings: {
      enabled: true,
      name: 'Repository Course',
      prefix: 'COURSE',
      task_list: 'School',
      assessment_task_list: 'Tests',
      ai_instructions: '',
      gemini_reasoning: 'medium',
      timezone: 'America/New_York',
      meeting_days: ['mon', 'tue', 'wed', 'thu', 'fri'],
      source: {
        type: 'google_slides',
        url: 'https://docs.google.com/presentation/d/fixture/edit',
        page_id: 'slide-1',
        extraction: {
          mode: 'hybrid',
          thumbnail_size: 'large',
          assignments_default_due: 'next_class',
          same_day_action_kinds: ['bring', 'present', 'submit'],
        },
      },
    },
  }],
  connections: {
    google_client_configured: true,
    google_authorized: true,
    gemini_configured: true,
    canvas_configured: true,
    extraction_provider: 'gemini',
    extraction_label: 'Gemini · per-course models',
    extraction_ready: true,
    local_server: '127.0.0.1:8890',
    checks: [],
  },
  latest_run: null,
  recent_runs: [],
  next_schedule: null,
}

const run: RunDetail = {
  id: 7,
  course_id: 'spanish',
  course_name: 'Repository Course',
  trigger: 'manual',
  requested_mode: 'preview',
  status: 'awaiting_approval',
  stage: 'complete',
  created_at: '2026-08-11T20:00:00Z',
  started_at: '2026-08-11T20:00:00Z',
  finished_at: '2026-08-11T20:00:05Z',
  extraction_mode: 'hybrid',
  counts: { create: 1, uncertain: 1, unchanged: 1 },
  applied_counts: {},
  plan_hash: 'a'.repeat(64),
  include_past: false,
  cancel_requested: false,
  plan: {
    course_id: 'spanish',
    task_list: 'School',
    task_lists: ['School', 'Tests'],
    dry_run: true,
    extraction_mode: 'hybrid',
    fallback_reasons: [],
    actions: [
      { kind: 'create', title: 'Create me', reason: 'Not found remotely', due_date: '2026-08-14', task_list: 'School', desired: { details: 'Complete questions 1–5.', source_url: 'https://canvas.example/agenda', assignment_url: 'https://canvas.example/courses/7/assignments/10', source_text: 'Questions 1–5', due_basis: 'next class', action_kind: 'complete', classification: 'homework', task_type: 'assignment', destination_task_list: 'School' } },
      { kind: 'uncertain', title: 'Review me', reason: 'Evidence is ambiguous' },
      { kind: 'unchanged', title: 'Leave me', reason: 'No changes needed' },
    ],
  },
  events: [
    { id: 1, run_id: 7, sequence: 1, created_at: '2026-08-11T20:00:01Z', stage: 'validate_configuration', event_type: 'stage_completed', level: 'info', message: 'Validated', metadata: {} },
    { id: 2, run_id: 7, sequence: 2, created_at: '2026-08-11T20:00:02Z', stage: 'authenticate_services', event_type: 'stage_completed', level: 'info', message: 'Authenticated', metadata: {} },
  ],
}

class EventSourceStub extends EventTarget {
  static instances: EventSourceStub[] = []
  onerror: (() => void) | null = null
  close = vi.fn()

  constructor(public url: string) {
    super()
    EventSourceStub.instances.push(this)
  }
}

function jsonResponse(value: unknown, status = 200) {
  return new Response(status === 204 ? null : JSON.stringify(value), {
    status,
    headers: status === 204 ? undefined : { 'Content-Type': 'application/json' },
  })
}

function renderPage(node: ReactNode, path = '/') {
  return render(
    <SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}>
      <MemoryRouter initialEntries={[path]}>{node}</MemoryRouter>
    </SWRConfig>,
  )
}

beforeEach(() => {
  toast.mockReset()
  EventSourceStub.instances = []
  vi.stubGlobal('EventSource', EventSourceStub)
})

describe('operational pages', () => {
  it('allows a Canvas course to have no fallback acquisition', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(overview.courses)))
    renderPage(<CoursesPage />)

    expect(await screen.findByLabelText(/Presentation URL/)).toBeInTheDocument()
    const none = within(screen.getByRole('radiogroup', { name: 'Fallback source' })).getByRole('radio', { name: /None/ })
    fireEvent.click(none)

    expect(none).toBeChecked()
    expect(screen.getByText(/Canvas API content is the only agenda source/i)).toBeVisible()
    expect(screen.queryByLabelText(/Presentation URL/)).not.toBeInTheDocument()
  })

  it('saves course-specific AI instructions with the selected course only', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url === '/api/v1/courses/spanish' && init?.method === 'PUT') {
        return jsonResponse(overview.courses)
      }
      return jsonResponse(overview.courses)
    }))
    renderPage(<CoursesPage />)

    const instructions = await screen.findByLabelText(/^AI instructions/)
    fireEvent.change(instructions, {
      target: { value: 'Do not create homework tasks for reading assignments.' },
    })
    fireEvent.click(screen.getAllByRole('button', { name: 'Save changes' })[0])

    await waitFor(() => {
      const request = requests.find(
        (item) => item.url === '/api/v1/courses/spanish' && item.init?.method === 'PUT',
      )
      expect(request).toBeDefined()
      expect(JSON.parse(String(request?.init?.body))).toMatchObject({
        id: 'spanish',
        settings: {
          ai_instructions: 'Do not create homework tasks for reading assignments.',
        },
      })
    })
  })

  it('saves a unique per-course Gemini primary and fallback order', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      return jsonResponse(overview.courses)
    }))
    renderPage(<CoursesPage />)

    fireEvent.change(await screen.findByLabelText('Primary model'), {
      target: { value: 'gemini-3.5-flash' },
    })
    fireEvent.change(screen.getByLabelText('Fallback 1'), {
      target: { value: 'gemini-3.5-flash-lite' },
    })
    fireEvent.click(screen.getAllByRole('button', { name: 'Save changes' })[0])

    await waitFor(() => {
      const request = requests.find(
        (item) => item.url === '/api/v1/courses/spanish' && item.init?.method === 'PUT',
      )
      expect(JSON.parse(String(request?.init?.body))).toMatchObject({
        settings: {
          gemini_model: 'gemini-3.5-flash',
          gemini_reasoning: 'medium',
          gemini_fallback_models: [
            'gemini-3.5-flash-lite',
            'gemini-3.7-flash',
            'gemini-3.6-flash',
          ],
        },
      })
    })
  })

  it('saves and removes a temporary override for the selected course', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    let courses = structuredClone(overview.courses)
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (init?.method === 'PUT') courses = [{ ...courses[0], settings: JSON.parse(String(init.body)).settings }]
      return jsonResponse(courses)
    }))
    renderPage(<CoursesPage />)
    fireEvent.change(await screen.findByLabelText(/Canvas course ID/), { target: { value: '12604' } })
    fireEvent.click(screen.getByLabelText('Use a temporary agenda override'))
    fireEvent.change(screen.getByLabelText(/Target week starting Monday/), { target: { value: '2026-08-24' } })
    fireEvent.change(screen.getByLabelText(/Heading date on Canvas/), { target: { value: '2026-08-17' } })
    fireEvent.change(screen.getByLabelText(/Agenda page slug/), { target: { value: 'weekly-agenda' } })
    fireEvent.change(screen.getByLabelText(/Confirmation text/), { target: { value: 'Distinctive current worksheet' } })
    fireEvent.click(screen.getAllByRole('button', { name: 'Save changes' })[0])
    await waitFor(() => expect(requests.some((item) => item.init?.method === 'PUT')).toBe(true))
    expect(courses[0].settings.canvas_agenda_override).toEqual({
      page_slug: 'weekly-agenda', table_number: 1,
      expected_heading_date: '2026-08-17', target_week_start: '2026-08-24',
      required_text: 'Distinctive current worksheet',
    })
    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Save changes' })[0]).toBeDisabled())
    fireEvent.click(screen.getByLabelText('Use a temporary agenda override'))
    expect(screen.queryByLabelText(/Confirmation text/)).not.toBeInTheDocument()
    fireEvent.click(screen.getAllByRole('button', { name: 'Save changes' })[0])
    await waitFor(() => expect(courses[0].settings.canvas_agenda_override).toBeNull())
  })

  it('blocks an incomplete override and a target week that does not start Monday', async () => {
    const fetch = vi.fn(async () => jsonResponse(overview.courses))
    vi.stubGlobal('fetch', fetch)
    renderPage(<CoursesPage />)
    fireEvent.click(await screen.findByLabelText('Use a temporary agenda override'))
    fireEvent.click(screen.getAllByRole('button', { name: 'Save changes' })[0])
    expect(toast).toHaveBeenCalledWith('A temporary agenda override requires a Canvas course ID.', 'warning')
    fireEvent.change(screen.getByLabelText(/Canvas course ID/), { target: { value: '12604' } })
    fireEvent.change(screen.getByLabelText(/Agenda page slug/), { target: { value: 'weekly-agenda' } })
    fireEvent.change(screen.getByLabelText(/Confirmation text/), { target: { value: 'Distinctive current worksheet' } })
    fireEvent.change(screen.getByLabelText(/Target week starting Monday/), { target: { value: '2026-08-25' } })
    fireEvent.click(screen.getAllByRole('button', { name: 'Save changes' })[0])
    expect(toast).toHaveBeenCalledWith('The override target week must begin on a Monday.', 'warning')
    // Only the initial course load; the model panel's agent lookup is not a save.
    const courseCalls = fetch.mock.calls.filter((call) => !String((call as unknown[])[0]).includes('/settings/extraction-agent'))
    expect(courseCalls).toHaveLength(1)
  })

  it('shows expired overrides without enabling them for a new week', async () => {
    const courses = structuredClone(overview.courses)
    courses[0].settings.canvas_agenda_override = {
      page_slug: 'weekly-agenda', table_number: 1,
      expected_heading_date: '2020-01-06', target_week_start: '2020-01-13',
      required_text: 'Distinctive current worksheet',
    }
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(courses)))
    renderPage(<CoursesPage />)
    expect(await screen.findByText('Expired. Normal agenda discovery is in use.')).toBeVisible()
    expect(screen.getByLabelText(/Target week starting Monday/)).toHaveValue('2020-01-13')
  })

  it('renders desktop and mobile navigation from one route model', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(overview)))
    renderPage(<AppShell />)
    expect(await screen.findByLabelText('Primary navigation')).toBeVisible()
    expect(within(screen.getByLabelText('Primary navigation')).getAllByRole('link').map((link) => link.textContent)).toEqual(['Overview', 'Tasks', 'Runs', 'Courses', 'Schedules'])
    expect(screen.getByRole('link', { name: 'Settings' })).toHaveAttribute('href', '/settings')
    expect(await screen.findByRole('link', { name: /All systems ready/ })).toHaveAttribute('href', '/diagnostics')

    const mobile = screen.getByLabelText('Mobile navigation')
    expect(within(mobile).getAllByRole('link')).toHaveLength(4)
    fireEvent.click(within(mobile).getByRole('button', { name: 'More pages' }))
    expect(within(mobile).getAllByRole('menuitem').map((item) => item.textContent)).toEqual(['Schedules', 'Diagnostics', 'Settings'])
  })

  it('points the header at settings while setup is incomplete', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse({ ...overview, connections: { ...overview.connections, google_authorized: false } })))
    renderPage(<AppShell />)
    expect(await screen.findByRole('link', { name: /Finish setup/ })).toHaveAttribute('href', '/settings')
  })

  it('submits advanced preview policy and validates Monday rebasing', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url === '/api/v1/runs') return jsonResponse({ run_id: 44, status: 'queued' }, 202)
      return jsonResponse(overview)
    }))
    renderPage(<OverviewPage />)
    expect(await screen.findByRole('heading', { name: 'Everything is ready to sync' })).toBeVisible()

    const week = screen.getByRole('radiogroup', { name: 'Agenda week' })
    expect(within(week).getByRole('radio', { name: /^This week/ })).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(within(week).getByRole('radio', { name: /^Next week/ }))

    fireEvent.click(screen.getByRole('button', { name: 'More actions for Repository Course' }))
    fireEvent.click(screen.getByRole('menuitem', { name: 'Preview changes…' }))
    const dialog = screen.getByRole('dialog', { name: 'Preview changes' })
    expect(dialog).toContainElement(document.activeElement as HTMLElement)
    expect(within(dialog).getByRole('radio', { name: /^Next week/ })).toHaveAttribute('aria-checked', 'true')
    fireEvent.change(within(dialog).getByLabelText('Rebase fixture week (optional)'), {
      target: { value: '2026-08-11' },
    })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Start preview' }))
    expect(toast).toHaveBeenCalledWith('The test week must begin on a Monday.', 'warning')

    fireEvent.change(within(dialog).getByLabelText('Rebase fixture week (optional)'), {
      target: { value: '2026-08-10' },
    })
    fireEvent.click(within(dialog).getByLabelText('Include past-due changes'))
    fireEvent.click(within(dialog).getByRole('button', { name: 'Start preview' }))
    await waitFor(() => expect(requests.some((request) => request.url === '/api/v1/runs')).toBe(true))
    const mutation = requests.find((request) => request.url === '/api/v1/runs')!
    expect(JSON.parse(String(mutation.init?.body))).toMatchObject({
      course_id: 'spanish',
      mode: 'preview',
      week_selection: 'next_week',
      acquisition_strategy: 'auto',
      include_past: true,
      test_rebase_week: '2026-08-10',
    })
  })

  it('makes sync all the primary automatic action', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url === '/api/v1/runs/all') {
        return jsonResponse({ run_ids: [41, 42], capture_request_ids: ['capture-1'], status: 'queued' }, 202)
      }
      return jsonResponse(overview)
    }))
    const postMessage = vi.spyOn(window, 'postMessage')
    renderPage(<OverviewPage />)
    expect(await screen.findByRole('heading', { name: 'Everything is ready to sync' })).toBeVisible()

    const buttons = screen.getAllByRole('button')
    expect(buttons.findIndex((button) => button.textContent === 'Sync all courses')).toBeLessThan(
      buttons.findIndex((button) => button.getAttribute('aria-label') === 'Sync Repository Course'),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Sync all courses' }))

    await waitFor(() => expect(requests.some((request) => request.url === '/api/v1/runs/all')).toBe(true))
    expect(postMessage).toHaveBeenCalledWith(
      { source: 'canvas-task-sync-web', type: 'capture-requested' },
      window.location.origin,
    )
    expect(JSON.parse(String(requests.find((request) => request.url === '/api/v1/runs/all')?.init?.body))).toMatchObject({ mode: 'auto_apply' })
    expect(toast).toHaveBeenCalledWith('Started syncing 2 courses.', 'success')
  })

  it('syncs one course from its row and lists the runs that need attention', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    const runs = [
      { ...run, id: 9, status: 'failed', requested_mode: 'auto_apply', error_summary: 'Canvas returned 403 for the agenda page.' },
    ]
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url === '/api/v1/runs' && init?.method === 'POST') return jsonResponse({ run_id: 45, status: 'queued' }, 202)
      if (url.startsWith('/api/v1/runs')) return jsonResponse(runs)
      if (url.startsWith('/api/v1/schedules')) return jsonResponse({ items: [], occurrences: [] })
      return jsonResponse(overview)
    }))
    renderPage(<OverviewPage />)

    expect(await screen.findByRole('heading', { name: '1 course needs a look' })).toBeVisible()
    expect(screen.getByRole('link', { name: /Repository Course sync failed/ })).toHaveAttribute('href', '/runs/9')

    fireEvent.click(screen.getByRole('button', { name: 'Sync Repository Course' }))
    await waitFor(() => expect(requests.some((request) => request.url === '/api/v1/runs' && request.init?.method === 'POST')).toBe(true))
    const body = JSON.parse(String(requests.find((request) => request.url === '/api/v1/runs' && request.init?.method === 'POST')?.init?.body))
    expect(body).toMatchObject({ course_id: 'spanish', mode: 'auto_apply', week_selection: 'this_week', acquisition_strategy: 'auto', include_past: false })
    await waitFor(() => expect(toast).toHaveBeenCalledWith('Syncing Repository Course.', 'info'))
  })

  it('shows runs from every course by default and supports course filtering', async () => {
    const allCoursesOverview = {
      ...overview,
      courses: [
        ...overview.courses,
        { ...overview.courses[0], id: 'literature', settings: { ...overview.courses[0].settings, name: 'AP Literature' } },
      ],
    }
    const requests: string[] = []
    const runs = [
      { ...run, id: 8, course_id: 'literature', course_name: 'AP Literature', status: 'failed' },
      { ...run, id: 7, course_id: 'spanish', course_name: 'Repository Course', status: 'succeeded' },
    ]
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      requests.push(url)
      if (url.startsWith('/api/v1/runs')) return jsonResponse(runs)
      return jsonResponse(allCoursesOverview)
    }))

    renderPage(<RunsPage />)

    expect(await screen.findByRole('link', { name: /AP Literature/ })).toBeVisible()
    expect(screen.getByRole('link', { name: /Repository Course/ })).toBeVisible()
    expect(screen.getByLabelText('Course filter')).toHaveValue('')
    fireEvent.change(screen.getByLabelText('Course filter'), { target: { value: 'literature' } })
    await waitFor(() => expect(requests).toContain('/api/v1/runs?course_id=literature'))
  })

  it('deletes a course only after explicit confirmation', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url === '/api/v1/courses/spanish' && init?.method === 'DELETE') return jsonResponse([])
      return jsonResponse(overview.courses)
    }))
    renderPage(<CoursesPage />)
    expect(await screen.findByRole('heading', { name: 'Repository Course' })).toBeVisible()

    fireEvent.click(screen.getByRole('button', { name: 'Delete course' }))
    const dialog = screen.getByRole('dialog', { name: 'Delete Repository Course?' })
    expect(within(dialog).getByText(/deletes every schedule assigned to it/i)).toBeVisible()
    expect(within(dialog).getByText(/existing Google Tasks are kept/i)).toBeVisible()
    expect(requests.some((request) => request.init?.method === 'DELETE')).toBe(false)

    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete course' }))

    expect(await screen.findByText('Add your first course')).toBeVisible()
    expect(requests).toContainEqual(expect.objectContaining({
      url: '/api/v1/courses/spanish',
      init: expect.objectContaining({ method: 'DELETE' }),
    }))
    expect(toast).toHaveBeenCalledWith(
      'Course deleted. Existing Google Tasks and run history were kept.',
      'success',
    )
  })

  it('derives a new course ID from its name until the ID is edited', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(overview.courses)))
    renderPage(<CoursesPage />)
    expect(await screen.findByRole('heading', { name: 'Repository Course' })).toBeVisible()

    fireEvent.click(screen.getByRole('button', { name: 'Add course' }))
    fireEvent.change(screen.getByLabelText('Course name'), { target: { value: 'AP World History' } })
    expect(screen.getByLabelText(/^Course ID/)).toHaveValue('ap_world_history')
    fireEvent.change(screen.getByLabelText(/^Course ID/), { target: { value: 'world' } })
    fireEvent.change(screen.getByLabelText('Course name'), { target: { value: 'AP World History II' } })
    expect(screen.getByLabelText(/^Course ID/)).toHaveValue('world')
    expect(screen.getByRole('button', { name: 'Create course' })).toBeEnabled()
  })

  it('filters an immutable plan and requires explicit apply confirmation', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(run)))
    renderPage(
      <Routes><Route path="/runs/:runId" element={<RunDetailPage />} /></Routes>,
      '/runs/7',
    )
    expect(await screen.findByText('2 of 7 stages')).toBeVisible()
    expect(EventSourceStub.instances).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: /Changes 1/ }))
    expect(screen.getByText('Create me')).toBeVisible()
    expect(screen.getByText('School')).toBeVisible()
    expect(screen.queryByText('Review me')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Apply 1 change' }))
    expect(screen.getByRole('dialog', { name: 'Apply 1 change?' })).toBeVisible()
    expect(screen.getByText(/no Google Task is deleted/i)).toBeVisible()
  })

  it('coalesces run events and closes and refreshes once on complete', async () => {
    const fetch = vi.fn(async () => jsonResponse({ ...run, status: 'running' }))
    vi.stubGlobal('fetch', fetch)
    renderPage(<Routes><Route path="/runs/:runId" element={<RunDetailPage />} /></Routes>, '/runs/7')
    await waitFor(() => expect(EventSourceStub.instances).toHaveLength(1))
    const [source] = EventSourceStub.instances
    expect(source.url).toBe('/api/v1/runs/7/events')

    act(() => {
      source.dispatchEvent(new Event('stage_completed'))
      source.dispatchEvent(new Event('stage_completed'))
      source.dispatchEvent(new Event('action_applied'))
    })
    expect(fetch).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2))

    fetch.mockImplementation(async () => jsonResponse(run))
    act(() => {
      source.dispatchEvent(new Event('run_completed'))
      source.dispatchEvent(new MessageEvent('complete', { data: JSON.stringify({ run_id: 7, status: run.status }) }))
      source.onerror?.()
    })
    expect(await screen.findByText('Ready to review')).toBeVisible()
    expect(fetch).toHaveBeenCalledTimes(3)
    expect(source.close).toHaveBeenCalledTimes(1)
    expect(EventSourceStub.instances).toHaveLength(1)
  })

  it('closes a legacy stream on error and reads the terminal run once', async () => {
    const fetch = vi.fn(async () => jsonResponse({ ...run, status: 'running' }))
    vi.stubGlobal('fetch', fetch)
    renderPage(<Routes><Route path="/runs/:runId" element={<RunDetailPage />} /></Routes>, '/runs/7')
    await waitFor(() => expect(EventSourceStub.instances).toHaveLength(1))
    const [source] = EventSourceStub.instances

    fetch.mockImplementation(async () => jsonResponse(run))
    act(() => source.onerror?.())
    expect(await screen.findByText('Ready to review')).toBeVisible()
    act(() => source.onerror?.())

    expect(source.close).toHaveBeenCalledTimes(1)
    expect(fetch).toHaveBeenCalledTimes(2)
    expect(EventSourceStub.instances).toHaveLength(1)
  })

  it('shows the generated description and exact assignment link in plan details', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => jsonResponse(run)))
    renderPage(
      <Routes><Route path="/runs/:runId" element={<RunDetailPage />} /></Routes>,
      '/runs/7',
    )

    fireEvent.click(await screen.findByRole('button', { name: /Create me/ }))

    expect(screen.getByRole('heading', { name: 'AI-generated description' })).toBeVisible()
    expect(screen.getByText('Complete questions 1–5.')).toBeVisible()
    expect(screen.getByRole('link', { name: /Open assignment/ })).toHaveAttribute(
      'href',
      'https://canvas.example/courses/7/assignments/10',
    )
  })

  it('switches the extraction agent for every course from Settings', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    const providers = [
      { id: 'gemini', label: 'Gemini', status: { ready: true, detail: 'API key configured' }, models: [{ id: 'gemini-3.7-flash', label: '3.7 flash', efforts: ['low', 'medium', 'high'] }] },
      { id: 'claude', label: 'Claude', status: { ready: true, detail: 'Claude sign-in found on this machine' }, models: [
        { id: 'claude-sonnet-5-5', label: 'Sonnet 5.5', efforts: ['low', 'medium', 'high', 'xhigh', 'max'] },
        { id: 'claude-haiku-4-5-20251001', label: 'Haiku 4.5', efforts: [] },
        { id: 'claude-opus-5-5', label: 'Opus 5.5', efforts: ['low', 'medium', 'high', 'xhigh', 'max'] },
      ] },
      { id: 'codex', label: 'Codex', status: { ready: false, detail: 'Sign in to Codex on this machine: run `codex login`.' }, models: [
        { id: 'gpt-6-luna', label: 'GPT-6 Luna', efforts: ['low', 'medium', 'high', 'xhigh', 'max'] },
        { id: 'gpt-6.1-sol', label: 'GPT-6.1 Sol', efforts: ['low', 'medium', 'high', 'xhigh', 'max'] },
      ] },
    ]
    let agent = { settings: { provider: 'gemini', model: null as string | null, effort: 'high' }, label: 'Gemini · per-course models', parallel_turns: 3, providers }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url.includes('/settings/extraction-agent')) {
        if (init?.method === 'PUT') {
          const settings = JSON.parse(String(init.body))
          agent = { ...agent, settings, label: `Claude · Sonnet 5.5 · ${settings.effort} effort` }
        }
        return jsonResponse(agent)
      }
      if (url.includes('/settings/extension')) return jsonResponse({ server_url: '', pairing_token: '', capture_ttl_seconds: 900, supported_sources: [], load_unpacked_path: '', captures: [] })
      return jsonResponse({ connections: { ...overview.connections, checks: [] }, general: { history_retention_days: 90 }, paths: { control_database: '', state_database: '', config: '' } })
    }))
    renderPage(<SettingsPage />)

    const group = await screen.findByRole('radiogroup', { name: 'Extraction agent' })
    await waitFor(() => expect(within(group).getByRole('radio', { name: 'Gemini' })).toHaveAttribute('aria-checked', 'true'))
    expect(screen.getByLabelText('Model')).toHaveValue('')
    expect(screen.getByText('Set per course')).toBeVisible()

    fireEvent.click(within(group).getByRole('radio', { name: 'Claude' }))
    await waitFor(() => expect(within(group).getByRole('radio', { name: 'Claude' })).toHaveAttribute('aria-checked', 'true'))
    const saved = requests.find((request) => request.init?.method === 'PUT')!
    expect(saved.url).toContain('/api/v1/settings/extraction-agent')
    expect(JSON.parse(String(saved.init?.body))).toEqual({ provider: 'claude', model: 'claude-sonnet-5-5', effort: 'high' })
    expect(screen.getByLabelText('Model')).toHaveValue('claude-sonnet-5-5')
    expect(screen.getByRole('option', { name: 'Haiku 4.5' })).toBeInTheDocument()
    expect(screen.getByLabelText('Effort')).toHaveValue('high')
    expect(toast).toHaveBeenCalledWith('Extraction agent: Claude · Sonnet 5.5 · high effort.', 'success')
  })

  it('keeps API keys write-only and restores focus after the settings modal', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    const settings = {
      connections: { ...overview.connections, checks: [] },
      general: { history_retention_days: 90 },
      paths: { control_database: 'control.sqlite3', state_database: 'state.sqlite3', config: 'courses.yaml' },
    }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url.includes('/gemini-key')) return jsonResponse(null, 204)
      if (url.includes('/settings/extraction-agent')) return jsonResponse({
        settings: { provider: 'gemini', model: null, effort: 'medium' },
        label: 'Gemini · per-course models',
        parallel_turns: 3,
        providers: [{ id: 'gemini', label: 'Gemini', status: { ready: true, detail: 'API key configured' }, models: [] }],
      })
      if (url.includes('/settings/extension')) return jsonResponse({
        server_url: 'http://127.0.0.1:8890',
        pairing_token: 'pairing-token-fixture',
        capture_ttl_seconds: 900,
        supported_sources: ['google_slides', 'google_docs', 'google_sheets'],
        load_unpacked_path: 'C:\\project\\extension\\dist',
        captures: [],
      })
      return jsonResponse(settings)
    }))
    renderPage(<SettingsPage />)
    const open = await screen.findByRole('button', { name: 'Replace key' })
    open.focus()
    fireEvent.click(open)
    const input = screen.getByLabelText('API key')
    fireEvent.change(input, { target: { value: 'super-private-test-key' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save key' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(document.activeElement).toBe(open))
    expect(screen.queryByDisplayValue('super-private-test-key')).not.toBeInTheDocument()
    const mutation = requests.find((request) => request.url.includes('/gemini-key'))!
    expect(JSON.parse(String(mutation.init?.body))).toEqual({ api_key: 'super-private-test-key' })

    fireEvent.click(screen.getByRole('button', { name: 'Chrome extension' }))
    expect(screen.getByRole('heading', { name: 'Chrome extension' })).toBeVisible()
    expect(screen.getByLabelText('Extension pairing token')).toHaveValue('pairing-token-fixture')
  })

  it('replaces the Canvas token write-only and shows the token check result', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url.includes('/canvas-token')) return jsonResponse(null, 204)
      if (url.includes('/canvas/test')) return jsonResponse({ check: { key: 'canvas_api', label: 'Canvas API', state: 'error', summary: 'Canvas rejected the token. It may be expired or revoked.', details: {} } })
      if (url.includes('/settings/extraction-agent')) return jsonResponse({ settings: { provider: 'gemini', model: null, effort: 'medium' }, label: 'Gemini', parallel_turns: 3, providers: [] })
      if (url.includes('/settings/extension')) return jsonResponse({ server_url: '', pairing_token: '', capture_ttl_seconds: 900, supported_sources: [], load_unpacked_path: '', captures: [] })
      return jsonResponse({ connections: { ...overview.connections, checks: [] }, general: { history_retention_days: 90 }, paths: { control_database: '', state_database: '', config: '' } })
    }))
    renderPage(<SettingsPage />, '/settings?section=canvas')

    expect(await screen.findByRole('heading', { name: 'Canvas' })).toBeVisible()
    fireEvent.click(await screen.findByRole('button', { name: 'Test token' }))
    expect(await screen.findByText('Canvas rejected the token. It may be expired or revoked.')).toBeVisible()

    fireEvent.click(screen.getByRole('button', { name: 'Replace token' }))
    fireEvent.change(screen.getByLabelText('Canvas access token'), { target: { value: '1234~fresh-canvas-token' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save token' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.queryByDisplayValue('1234~fresh-canvas-token')).not.toBeInTheDocument()
    expect(screen.queryByText('Canvas rejected the token. It may be expired or revoked.')).not.toBeInTheDocument()
    const mutation = requests.find((request) => request.url.includes('/canvas-token'))!
    expect(JSON.parse(String(mutation.init?.body))).toEqual({ token: '1234~fresh-canvas-token' })
  })

  it('shows the setup checklist only until every connection is ready', async () => {
    const connections = { ...overview.connections, google_authorized: false, checks: [] }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input)
      if (url.includes('/settings/extraction-agent')) return jsonResponse({ settings: { provider: 'gemini', model: null, effort: 'medium' }, label: 'Gemini', parallel_turns: 3, providers: [] })
      if (url.includes('/settings/extension')) return jsonResponse({ server_url: '', pairing_token: '', capture_ttl_seconds: 900, supported_sources: [], load_unpacked_path: '', captures: [] })
      return jsonResponse({ connections, general: { history_retention_days: 90 }, paths: { control_database: '', state_database: '', config: '' } })
    }))
    renderPage(<SettingsPage />, '/settings?section=data')

    expect(await screen.findByRole('heading', { name: 'Finish setting up' })).toBeVisible()
    expect(screen.getByText('3 of 4 done')).toBeVisible()
    expect(screen.getByRole('heading', { name: 'Data & privacy' })).toBeVisible()
    fireEvent.click(screen.getByRole('button', { name: 'Set up' }))
    expect(await screen.findByRole('heading', { name: 'Google account' })).toBeVisible()
    expect(screen.getByRole('button', { name: 'Authorize' })).toBeEnabled()
  })

  it('turns a schedule on and off from the list without opening it', async () => {
    const requests: Array<{ url: string; init?: RequestInit }> = []
    const schedule = { id: 3, name: 'Weekday evening sync', course_id: 'spanish', weekdays: [0, 1, 2, 3, 4], local_time: '19:00:00', timezone: 'America/New_York', mode: 'auto_apply', enabled: true, next_run_at: null, last_run_at: null, last_result: null, created_at: '2026-08-01T00:00:00Z', updated_at: '2026-08-01T00:00:00Z' }
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      requests.push({ url, init })
      if (url.includes('/bootstrap')) return jsonResponse({ csrf_token: 'csrf' })
      if (url.endsWith('/disable')) return jsonResponse({ ...schedule, enabled: false })
      if (url.startsWith('/api/v1/schedules')) return jsonResponse({ items: [schedule], occurrences: [] })
      return jsonResponse(overview)
    }))
    renderPage(<SchedulesPage />)

    expect(await screen.findByText('Weekdays at 7:00 PM')).toBeVisible()
    fireEvent.click(screen.getByRole('switch', { name: 'Pause Weekday evening sync' }))
    await waitFor(() => expect(requests).toContainEqual(expect.objectContaining({ url: '/api/v1/schedules/3/disable', init: expect.objectContaining({ method: 'POST' }) })))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await waitFor(() => expect(toast).toHaveBeenCalledWith('Weekday evening sync is paused.', 'info'))
  })
})
