import React from 'react';
import { reportError } from '../lib/errorReporting.js';

/**
 * Catches a crash while rendering (instead of a blank page): reports it to the server and offers to retry
 * or reload. `compact` is for one part of the page (a message, a video) so the rest keeps working.
 */
export default class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error, info) {
    reportError(error, { component: info?.componentStack || '' });
  }

  render() {
    if (!this.state.error) return this.props.children;
    const retry = () => this.setState({ error: null });
    if (this.props.compact) {
      return (
        <div className="error-boundary error-boundary--compact" role="alert">
          <span>Cet élément n’a pas pu s’afficher.</span>
          <button type="button" onClick={retry}>Réessayer</button>
        </div>
      );
    }
    return (
      <div className="error-boundary" role="alert">
        <h2>Une erreur est survenue</h2>
        <p>Elle a été signalée automatiquement. Vos discussions sont conservées sur cet appareil.</p>
        <div className="error-boundary__actions">
          <button type="button" onClick={retry}>Réessayer</button>
          <button type="button" onClick={() => window.location.reload()}>Recharger la page</button>
        </div>
      </div>
    );
  }
}
