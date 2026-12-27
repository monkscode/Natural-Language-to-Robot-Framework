import { Link } from 'react-router-dom'
import {
  Card,
  CardDescription,
  CardHeader,
  CardTitle,
} from '@/components/ui/card'
import { ArrowLeft } from 'lucide-react'

function LogoMark({ size = 40 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 32 32" fill="none" aria-hidden="true">
      <rect width="32" height="32" rx="7" fill="#18181b" />
      <path d="M7 10 L7 22 L19 16 Z" fill="white" />
      <path d="M22 10 Q29.5 16 22 22" stroke="#F97316" strokeWidth="2.5" strokeLinecap="round" fill="none" />
      <circle cx="28.5" cy="16" r="1.8" fill="#F97316" />
    </svg>
  )
}

/** No mail service exists: an operator sets the password (tools/reset_user_password.py). */
export default function ForgotPasswordPage() {
  return (
    <div className="flex min-h-svh flex-col items-center justify-center bg-muted p-6 md:p-10">
      <div className="w-full max-w-sm">
        <div className="flex flex-col gap-6">
          <Card>
            <CardHeader className="text-center">
              <div className="flex justify-center mb-3">
                <LogoMark size={44} />
              </div>
              <CardTitle className="text-xl">Reset your password</CardTitle>
              <CardDescription>
                Mark 1 does not send emails. Ask your administrator to set a new password for you.
              </CardDescription>
            </CardHeader>
          </Card>

          <Link
            to="/login"
            className="flex items-center justify-center gap-1.5 text-sm text-muted-foreground hover:text-foreground transition-colors"
          >
            <ArrowLeft className="h-3.5 w-3.5" /> Back to sign in
          </Link>
        </div>
      </div>
    </div>
  )
}
