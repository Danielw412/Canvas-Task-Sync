import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { SWRConfig } from 'swr'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import TasksPage from './TasksPage'

const { toast } = vi.hoisted(() => ({ toast: vi.fn() }))
vi.mock('../components/AppContext', () => ({
  useApp: () => ({ selectedCourseId: 'physics', toast }),
}))

const course = {
  id: 'physics',
  readiness: 'healthy',
  readiness_message: 'Ready',
  settings: {
    enabled: true,
    name: 'AP Physics C',
    prefix: 'PHYSICS',
    task_list: 'School',
    assessment_task_list: 'Tests',
    ai_instructions: '',
    gemini_reasoning: 'medium',
    timezone: 'America/New_York',
    meeting_days: ['mon'],
    source: { type: 'none', extraction: { mode: 'text', thumbnail_size: 'large', assignments_default_due: 'next_class', same_day_action_kinds: [] } },
  },
}

const task = {
  logical_id: 'logical-1',
  course: { id: 'physics', name: 'AP Physics C', prefix: 'PHYSICS' },
  title: '[PHYSICS] Existing task',
  display_title: 'Existing task',
  details: 'Original notes',
  due_date: '2026-09-05',
  completed: false,
  completion_status: 'incomplete',
  classification: 'homework',
  task_type: 'assignment',
  action_kind: 'complete',
  manually_managed: false,
  google_task: { task_id: 'google-1', tasklist_title: 'School', status: 'needsAction' },
  source: { type: 'canvas', url: null, assignment_url: null },
  canvas: { assignment_url: null },
}

const chemistryCourse = { ...course, id: 'chemistry', settings: { ...course.settings, name: 'AP Chemistry', prefix: 'CHEM' } }

const chemistryTask = {
  ...task,
  logical_id: 'logical-2',
  course: { id: 'chemistry', name: 'AP Chemistry', prefix: 'CHEM' },
  title: '[CHEM] Unit 2 packet',
  display_title: 'Unit 2 packet',
  google_task: { ...task.google_task, task_id: 'google-2' },
}

function response(value: unknown, status = 200) {
  return new Response(JSON.stringify(value), { status, headers: { 'Content-Type': 'application/json' } })
}

function readsOf(url: string) {
  return vi.mocked(fetch).mock.calls.filter(([input, options]) => input === url && !options?.method).length
}

describe('TasksPage', () => {
  beforeEach(() => {
    toast.mockReset()
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input)
      if (url === '/api/v1/tasks' && !init?.method) return response([task, chemistryTask])
      if (url === '/api/v1/courses') return response([course, chemistryCourse])
      if (url === '/api/v1/bootstrap') return response({ csrf_token: 'csrf-token' })
      if (url === '/api/v1/tasks' && init?.method === 'POST') {
        return response({ ...task, logical_id: 'manual-1', display_title: 'New reading', manually_managed: true }, 201)
      }
      if (url === '/api/v1/tasks/logical-1' && init?.method === 'PUT') {
        return response({ ...task, display_title: 'Edited task', manually_managed: true })
      }
      throw new Error(`Unexpected request: ${url}`)
    }))
  })

  function renderPage() {
    return render(<SWRConfig value={{ provider: () => new Map(), dedupingInterval: 0 }}><TasksPage /></SWRConfig>)
  }

  it('shows tasks from every course by default and filters by course', async () => {
    renderPage()
    await screen.findByText('Existing task')
    expect(screen.getByText('Unit 2 packet')).toBeInTheDocument()
    const courseFilter = screen.getByLabelText('Course filter')
    expect(courseFilter).toHaveValue('')

    await screen.findByRole('option', { name: 'AP Chemistry' })
    fireEvent.change(courseFilter, { target: { value: 'chemistry' } })
    expect(screen.queryByText('Existing task')).not.toBeInTheDocument()
    expect(screen.getByText('Unit 2 packet')).toBeInTheDocument()
  })

  it('groups open tasks by due date and counts each status', async () => {
    renderPage()
    expect(await screen.findByRole('heading', { name: /Overdue/ })).toBeVisible()
    expect(screen.getByRole('radio', { name: /Open/ })).toHaveTextContent('Open 2')
    expect(screen.getByRole('radio', { name: /Completed/ })).toHaveTextContent('Completed 0')
  })

  it('refreshes Google Tasks on request and skips focus and reconnect refreshes', async () => {
    renderPage()
    await screen.findByText('Existing task')

    fireEvent.focus(window)
    fireEvent(window, new Event('online'))
    await waitFor(() => expect(readsOf('/api/v1/courses')).toBeGreaterThan(1))
    expect(readsOf('/api/v1/tasks')).toBe(1)

    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }))
    await waitFor(() => expect(readsOf('/api/v1/tasks')).toBe(2))
  })

  it('creates and edits Google-backed tasks', async () => {
    const { container } = renderPage()
    await screen.findByText('Existing task')
    expect(container.querySelector('.tasks-page')).toHaveClass('page--tasks')

    fireEvent.click(screen.getByRole('button', { name: 'New task' }))
    expect(screen.getByRole('dialog')).toContainElement(screen.getByText('Create task'))
    fireEvent.change(screen.getByLabelText('Task name'), { target: { value: 'New reading' } })
    fireEvent.change(screen.getByLabelText('Description / notes'), { target: { value: 'Read pages 40–52.' } })
    fireEvent.click(screen.getByRole('button', { name: 'Create task' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/tasks', expect.objectContaining({ method: 'POST' })))
    await waitFor(() => expect(readsOf('/api/v1/tasks')).toBe(2))

    fireEvent.click(await screen.findByText('Existing task'))
    const name = screen.getByLabelText('Task name')
    fireEvent.change(name, { target: { value: 'Edited task' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() => expect(fetch).toHaveBeenCalledWith('/api/v1/tasks/logical-1', expect.objectContaining({ method: 'PUT' })))
    await waitFor(() => expect(readsOf('/api/v1/tasks')).toBe(3))
  })
})
