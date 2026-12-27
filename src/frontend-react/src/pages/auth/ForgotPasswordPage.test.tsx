/**
 * ForgotPasswordPage — says who can set a new password.
 *
 * No mail service exists, so the page must never promise a mail: an operator
 * sets the new password with tools/reset_user_password.py.
 */
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'

import ForgotPasswordPage from './ForgotPasswordPage'

afterEach(() => { vi.unstubAllGlobals() })

it('sends the visitor to an administrator, asks for nothing and calls nothing', () => {
  const fetchSpy = vi.fn()
  vi.stubGlobal('fetch', fetchSpy)

  const { container } = render(<MemoryRouter><ForgotPasswordPage /></MemoryRouter>)

  expect(screen.getByText('Reset your password')).toBeInTheDocument()
  expect(screen.getByText(
    'Mark 1 does not send emails. Ask your administrator to set a new password for you.',
  )).toBeInTheDocument()
  expect(container.querySelector('form, input, button')).toBeNull()
  expect(container.textContent).not.toMatch(/sent|send you|reset link|check your email/i)
  expect(fetchSpy).not.toHaveBeenCalled()
})

it('offers the way back to sign in', () => {
  render(<MemoryRouter><ForgotPasswordPage /></MemoryRouter>)

  expect(screen.getByRole('link', { name: /back to sign in/i })).toHaveAttribute('href', '/login')
})
