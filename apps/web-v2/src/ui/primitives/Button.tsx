import { forwardRef, useId, type ButtonHTMLAttributes } from 'react'
import { cx } from './utils'
export type ButtonProps = ButtonHTMLAttributes<HTMLButtonElement> & { busy?: boolean; disabledWhy?: string; variant?: 'primary' | 'secondary' | 'ghost' | 'danger' | 'outline' }
export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button({ busy, disabled, disabledWhy, variant, children, className, ...props }, ref) {
  const reasonId = useId()
  const isDisabled = Boolean(disabled || busy)
  return <><button ref={ref} type={props.type ?? 'button'} {...props} disabled={isDisabled} aria-busy={busy || undefined} aria-describedby={isDisabled && disabledWhy ? reasonId : props['aria-describedby']} className={cx('v2-button', variant && `v2-button-${variant}`, className)}>{children}</button>{isDisabled && disabledWhy ? <span id={reasonId} className="v2-sr-only">{disabledWhy}</span> : null}</>
})
