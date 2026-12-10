import type { ButtonHTMLAttributes } from 'react';

interface AsyncButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  /** True while the action's request is in flight. */
  pending?: boolean;
  /** Label shown while pending, e.g. "Saving…". Optional — when omitted the button content is kept and only a spinner is added. */
  pendingLabel?: string;
  /** Show a spinner while pending (default true). */
  showSpinner?: boolean;
}

/**
 * Drop-in replacement for the app's raw ``<button className="btn …">`` usage.
 *
 * Renders exactly the same markup/classes as the existing buttons (no visual
 * redesign), and adds the production interaction states:
 * - pending: spinner + optional pendingLabel, ``disabled`` + ``aria-busy``
 * - always re-enabled on success/error (the caller just flips ``pending``)
 * - keeps native button semantics, so keyboard activation and :focus-visible
 *   focus rings keep working
 */
export function AsyncButton({
  pending = false,
  pendingLabel,
  showSpinner = true,
  disabled,
  className,
  children,
  ...rest
}: AsyncButtonProps) {
  const isPending = pending;
  return (
    <button
      {...rest}
      className={className}
      disabled={disabled || isPending}
      aria-busy={isPending || undefined}
      aria-disabled={disabled || isPending || undefined}
      aria-live={isPending ? 'polite' : undefined}
    >
      {isPending && showSpinner && (
        <span className="spinner btn-spinner" aria-hidden="true" />
      )}
      {isPending && pendingLabel ? pendingLabel : children}
    </button>
  );
}