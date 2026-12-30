import { forwardRef } from 'react'
import { cx } from './utils'
export const Textarea = forwardRef<HTMLTextAreaElement, React.TextareaHTMLAttributes<HTMLTextAreaElement>>(function Textarea({ className, ...props }, ref) { return <textarea ref={ref} className={cx('v2-input v2-textarea', className)} {...props} /> })
