import { useRef, useState } from 'react';
import { motion } from 'framer-motion';
import { AlertCircle, ArrowRight, Eye, EyeOff, Lock, User, Video } from 'lucide-react';
import { useAuth } from '../contexts/AuthContext';

export function Login() {
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [showPassword, setShowPassword] = useState(false);
  const { login, error, loading, clearError } = useAuth();
  // Local re-entrancy guard: even if Enter is pressed repeatedly before a
  // re-render, only one login request can be in flight.
  const submitInFlight = useRef(false);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (submitInFlight.current) return;
    submitInFlight.current = true;
    clearError();
    try {
      await login(username, password);
    } finally {
      submitInFlight.current = false;
    }
  };

  return (
    <div className="login-page">
      <div className="login-page__glow" aria-hidden="true" />
      <motion.div
        className="login-card"
        initial={{ opacity: 0, y: 16 }}
        animate={{ opacity: 1, y: 0 }}
        transition={{ duration: 0.35, ease: "easeOut" }}
      >
        <div className="login-card__header">
          <div className="login-card__logo" aria-hidden="true">
            <Video size={22} />
          </div>
          <span className="login-card__brand">AI Meeting Assistant</span>
        </div>

        <h1 className="login-card__title">Welcome back</h1>
        <p className="login-card__subtitle">Sign in to your account to continue</p>

        <form onSubmit={handleSubmit} className="login-form">
          <div className="form-group">
            <label htmlFor="username">Email or username</label>
            <div className="form-control">
              <User size={16} className="form-control__icon" aria-hidden="true" />
              <input
                id="username"
                type="text"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="you@company.com"
                autoComplete="username"
                autoFocus
                disabled={loading}
                required
              />
            </div>
          </div>

          <div className="form-group">
            <div className="form-group__row">
              <label htmlFor="password">Password</label>
            </div>
            <div className="form-control">
              <Lock size={16} className="form-control__icon" aria-hidden="true" />
              <input
                id="password"
                type={showPassword ? "text" : "password"}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Enter your password"
                autoComplete="current-password"
                disabled={loading}
                required
              />
              <button
                type="button"
                className="form-control__toggle"
                onClick={() => setShowPassword((v) => !v)}
                aria-label={showPassword ? "Hide password" : "Show password"}
                tabIndex={-1}
              >
                {showPassword ? <EyeOff size={16} /> : <Eye size={16} />}
              </button>
            </div>
          </div>

          {error && (
            <div className="login-error" role="alert">
              <AlertCircle size={15} />
              <span>{error}</span>
            </div>
          )}

          <button
            type="submit"
            className="btn btn--gradient login-btn"
            disabled={loading}
            aria-busy={loading || undefined}
          >
            {loading ? (
              <>
                <span className="spinner btn-spinner" aria-hidden="true" />
                Signing in…
              </>
            ) : (
              <>
                Sign In
                <ArrowRight size={16} />
              </>
            )}
          </button>
        </form>

        <p className="login-card__hint">
          Forgot your password? Contact your administrator for help.
        </p>
      </motion.div>

      <p className="login-page__footer">
        © {new Date().getFullYear()} AI Meeting Assistant · All rights reserved
      </p>
    </div>
  );
}