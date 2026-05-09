import { vscode } from '../vscodeApi.js';
import { Button } from './ui/Button.js';
import { Modal } from './ui/Modal.js';

interface TradingCabinetModalProps {
  isOpen: boolean;
  onClose: () => void;
  content: string | null;
  lastUpdated: string | null;
  onRefresh: () => void;
}

export function TradingCabinetModal({
  isOpen,
  onClose,
  content,
  lastUpdated,
  onRefresh,
}: TradingCabinetModalProps) {
  return (
    <Modal isOpen={isOpen} onClose={onClose} title="Trading Cabinet" className="w-240 max-w-full" zIndex={52}>
      <div className="px-10 pb-6">
        {lastUpdated && (
          <p className="text-xs text-text-muted mb-6">Last updated: {lastUpdated}</p>
        )}
        <div
          className="overflow-y-auto mb-8 border border-border"
          style={{
            maxHeight: '60vh',
            fontFamily: "'FS Pixel Sans', sans-serif",
            fontSize: '11px',
            lineHeight: 1.6,
            whiteSpace: 'pre-wrap',
            background: 'var(--color-bg-dark)',
            padding: '12px',
          }}
        >
          {content ??
            'No plan yet — The Planner will generate one at the next 15-minute refresh cycle.'}
        </div>
        <div className="flex gap-4">
          <Button variant="accent" onClick={onRefresh}>
            Refresh
          </Button>
          <Button variant="default" onClick={() => vscode.postMessage({ type: 'downloadTradingPlan' })}>
            Download
          </Button>
          <Button
            variant="default"
            onClick={() => vscode.postMessage({ type: 'uploadTradingContext' })}
          >
            Upload Context
          </Button>
        </div>
      </div>
    </Modal>
  );
}
