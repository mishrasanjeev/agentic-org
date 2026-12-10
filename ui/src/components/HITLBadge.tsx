import { useNavigate } from "react-router";
import { useOptionalRole } from "../contexts/AuthContext";
import { usePendingApprovals } from "../lib/pendingApprovals";
import { APPROVAL_ROLES } from "../lib/roles";

export default function HITLBadge() {
  const navigate = useNavigate();
  const role = useOptionalRole();
  const canApprove = APPROVAL_ROLES.includes(role);
  const { count } = usePendingApprovals(canApprove);

  if (!canApprove || count === 0) return null;
  return (
    <button onClick={() => navigate("/dashboard/approvals")}
      className="relative inline-flex items-center px-3 py-1 rounded-full bg-amber-100 text-amber-800 text-sm font-semibold animate-pulse"
      aria-label={`${count} pending approvals`}>{count} pending</button>
  );
}
