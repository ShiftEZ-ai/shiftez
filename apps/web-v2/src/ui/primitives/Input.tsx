import { forwardRef } from 'react'
import { cx } from './utils'
export const Input = forwardRef<HTMLInputElement, React.InputHTMLAttributes<HTMLInputElement>>(function Input({ className, ...props }, ref) { return <input ref={ref} className={cx('v2-input', className)} {...props} /> })
