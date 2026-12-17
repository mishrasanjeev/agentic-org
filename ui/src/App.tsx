import { lazy, Suspense } from "react";
import { Navigate, Route, Routes } from "react-router";
import { I18nextProvider } from "react-i18next";
import i18n from "./i18n";
import Analytics from "./components/Analytics";
import Layout from "./components/Layout";
import ProtectedRoute from "./components/ProtectedRoute";
import RouteSeo from "./components/RouteSeo";
import { AGENT_CREATOR_ROLES, ALL_ROLES, APPROVAL_ROLES, CONNECTOR_ROLES, LINEAGE_ROLES, SUPERVISOR_ROLES, WORKBENCH_ROLES } from "./lib/roles";

/* -- Critical path: Landing page loaded eagerly -- */
import Landing from "./pages/Landing";
import NotFound from "./pages/NotFound";
import { INSIGHTS_ROLES } from "@/lib/insights/metrics";
import { ENTITY_SEGMENTS } from "@/lib/insights/entities";
import LegacyRedirect from "@/components/LegacyRedirect";
import { defaultLandingForRole } from "@/contexts/AuthContext";

/* -- Lazy import with single auto-reload on stale chunk failure -- */
export function loadWithChunkRetry<T>(factory: () => Promise<T>): Promise<T> {
  return factory()
    .then((mod) => {
      try {
        sessionStorage.removeItem("chunk_reload");
      } catch {
        // ignore storage restrictions
      }
      return mod;
    })
    .catch((err) => {
      let alreadyReloaded: boolean;
      try {
        alreadyReloaded = sessionStorage.getItem("chunk_reload") === "1";
        if (!alreadyReloaded) {
          sessionStorage.setItem("chunk_reload", "1");
        } else {
          sessionStorage.removeItem("chunk_reload");
        }
      } catch {
        // Without sessionStorage we cannot guard against an infinite reload loop.
        throw err;
      }
      if (!alreadyReloaded) {
        window.location.reload();
        return new Promise<T>(() => {});
      }
      throw err;
    });
}

function lazyRetry(factory: () => Promise<{ default: React.ComponentType }>) {
  return lazy(() => loadWithChunkRetry(factory));
}

/* -- Everything else lazy-loaded -- */
const Login = lazyRetry(() => import("./pages/Login"));
const Signup = lazyRetry(() => import("./pages/Signup"));
const InviteAccept = lazyRetry(() => import("./pages/InviteAccept"));
const ForgotPassword = lazyRetry(() => import("./pages/ForgotPassword"));
const ResetPassword = lazyRetry(() => import("./pages/ResetPassword"));
const Evals = lazyRetry(() => import("./pages/Evals"));
const Pricing = lazyRetry(() => import("./pages/Pricing"));
const Support = lazyRetry(() => import("./pages/legal/Support"));
const Privacy = lazyRetry(() => import("./pages/legal/Privacy"));
const Terms = lazyRetry(() => import("./pages/legal/Terms"));
const Refund = lazyRetry(() => import("./pages/legal/Refund"));
const NetworkTerms = lazyRetry(() => import("./pages/legal/NetworkTerms"));
const Playground = lazyRetry(() => import("./pages/Playground"));
const Agents = lazyRetry(() => import("./pages/Agents"));
const AgentCreate = lazyRetry(() => import("./pages/AgentCreate"));
const SOPUpload = lazyRetry(() => import("./pages/SOPUpload"));
const Integrations = lazyRetry(() => import("./pages/Integrations"));
const AgentDetail = lazyRetry(() => import("./pages/AgentDetail"));
const Workflows = lazyRetry(() => import("./pages/Workflows"));
const WorkflowCreate = lazyRetry(() => import("./pages/WorkflowCreate"));
const WorkflowDetail = lazyRetry(() => import("./pages/WorkflowDetail"));
const WorkflowRun = lazyRetry(() => import("./pages/WorkflowRun"));
const Approvals = lazyRetry(() => import("./pages/Approvals"));
const ChatWorkspace = lazyRetry(() => import("./pages/ChatWorkspace"));
const Conversations = lazyRetry(() => import("./pages/Conversations"));
const Documents = lazyRetry(() => import("./pages/Documents"));
const Workbench = lazyRetry(() => import("./pages/Workbench"));
const Calls = lazyRetry(() => import("./pages/Calls"));
const Transactions = lazyRetry(() => import("./pages/Transactions"));
const Lineage = lazyRetry(() => import("./pages/Lineage"));
const GovernedCases = lazyRetry(() => import("./pages/GovernedCases"));
const GovernedCaseDetail = lazyRetry(() => import("./pages/GovernedCaseDetail"));
const Connectors = lazyRetry(() => import("./pages/Connectors"));
const ConnectorCreate = lazyRetry(() => import("./pages/ConnectorCreate"));
const ConnectorDetail = lazyRetry(() => import("./pages/ConnectorDetail"));
const RemoteMCP = lazyRetry(() => import("./pages/RemoteMCP"));
const Channels = lazyRetry(() => import("./pages/Channels"));
const CMOVendorSandboxConnectors = lazyRetry(() => import("./pages/CMOVendorSandboxConnectors"));
const Schemas = lazyRetry(() => import("./pages/Schemas"));
const ToolRegistryPage = lazyRetry(() => import("./pages/ToolRegistryPage"));
const MemoryConsolePage = lazyRetry(() => import("./pages/MemoryConsolePage"));
const SpendOperationsPage = lazyRetry(() => import("./pages/SpendOperationsPage"));
const Audit = lazyRetry(() => import("./pages/Audit"));
const Monitoring = lazyRetry(() => import("./pages/Monitoring"));
const Settings = lazyRetry(() => import("./pages/Settings"));
const AccountSecurity = lazyRetry(() => import("./pages/AccountSecurity"));
const AccessDenied = lazyRetry(() => import("./pages/AccessDenied"));
const Onboarding = lazyRetry(() => import("./pages/Onboarding"));
const SLAMonitor = lazyRetry(() => import("./pages/SLAMonitor"));
const PromptTemplates = lazyRetry(() => import("./pages/PromptTemplates"));
const SalesPipeline = lazyRetry(() => import("./pages/SalesPipeline"));
const OrgChart = lazyRetry(() => import("./pages/OrgChart"));
const CommerceRuntimeDemo = lazyRetry(() => import("./pages/CommerceRuntimeDemo"));
const CustomDomains = lazyRetry(() => import("./pages/CustomDomains"));
const SellEverywhere = lazyRetry(() => import("./pages/SellEverywhere"));
const Orders = lazyRetry(() => import("./pages/Orders"));

/* -- Role-specific dashboards -- */
const InsightsDashboard = lazyRetry(() => import("./pages/InsightsDashboard"));
const InsightsBiAccess = lazyRetry(() => import("./pages/InsightsBiAccess"));
const InsightsBudgets = lazyRetry(() => import("./pages/InsightsBudgets"));
const InsightsExplorer = lazyRetry(() => import("./pages/InsightsExplorer"));
const InsightsRun = lazyRetry(() => import("./pages/InsightsRun"));
const InsightsEntity = lazyRetry(() => import("./pages/InsightsEntity"));
const InsightsDownloads = lazyRetry(() => import("./pages/InsightsDownloads"));
const InsightsValue = lazyRetry(() => import("./pages/InsightsValue"));
const PlatformInsights = lazyRetry(() => import("./pages/PlatformInsights"));
const StatusPage = lazyRetry(() => import("./pages/Status"));
const SSOCallback = lazyRetry(() => import("./pages/SSOCallback"));
const MarketingOperations = lazyRetry(() => import("./pages/MarketingOperations"));

/* -- ABM Dashboard -- */
const ABMDashboard = lazyRetry(() => import("./pages/ABMDashboard"));

/* -- Report Schedules -- */
const ReportScheduler = lazyRetry(() => import("./pages/ReportScheduler"));
const RPASchedules = lazyRetry(() => import("./pages/RPASchedules"));
const AICredentials = lazyRetry(() => import("./pages/AICredentials"));
const AIConfig = lazyRetry(() => import("./pages/AIConfig"));
const ModelGateway = lazyRetry(() => import("./pages/ModelGateway"));
const Guardrails = lazyRetry(() => import("./pages/Guardrails"));

/* -- Knowledge Base, Voice, RPA, Industry Packs -- */
const KnowledgeBase = lazyRetry(() => import("./pages/KnowledgeBase"));
const VoiceSetup = lazyRetry(() => import("./pages/VoiceSetup"));
const RPAScripts = lazyRetry(() => import("./pages/RPAScripts"));
const IndustryPacks = lazyRetry(() => import("./pages/IndustryPacks"));
const AgentCatalogue = lazyRetry(() => import("./pages/AgentCatalogue"));

/* -- Billing -- */
const Billing = lazyRetry(() => import("./pages/Billing"));
const BillingCallback = lazyRetry(() => import("./pages/BillingCallback"));

/* -- Scope Enforcement -- */
const EnforceAuditLog = lazyRetry(() => import("./pages/EnforceAuditLog"));

/* -- Blog / Content pages -- */
const Blog = lazyRetry(() => import("./pages/blog/Blog"));
const BlogPost = lazyRetry(() => import("./pages/blog/BlogPost"));

/* -- Integration workflow page -- */
const IntegrationWorkflow = lazyRetry(() => import("./pages/IntegrationWorkflow"));
const OpenAgenticCommerceProtocol = lazyRetry(() => import("./pages/OpenAgenticCommerceProtocol"));

/* -- Google Ads landing pages -- */
const AdsLanding = lazyRetry(() => import("./pages/ads/AdsLanding"));

/* -- Resource / SEO content pages -- */
const Resources = lazyRetry(() => import("./pages/resources/Resources"));
const ResourcePage = lazyRetry(() => import("./pages/resources/ResourcePage"));
const Documentation = lazyRetry(() => import("./pages/Documentation"));

/* -- Explainer pages -- */
const HowGrantexWorks = lazyRetry(() => import("./pages/HowGrantexWorks"));

/* -- CxO Solution pages -- */
const CFOSolution = lazyRetry(() => import("./pages/CFOSolution"));
const CHROSolution = lazyRetry(() => import("./pages/CHROSolution"));
const CMOSolution = lazyRetry(() => import("./pages/CMOSolution"));
const COOSolution = lazyRetry(() => import("./pages/COOSolution"));
const CBOSolution = lazyRetry(() => import("./pages/CBOSolution"));

/* -- CA Firms / Company pages -- */
const CAFirmsSolution = lazyRetry(() => import("./pages/CAFirmsSolution"));
const CompanyDashboard = lazyRetry(() => import("./pages/CompanyDashboard"));
const CompanyOnboard = lazyRetry(() => import("./pages/CompanyOnboard"));
const CompanyDetail = lazyRetry(() => import("./pages/CompanyDetail"));
const CAOperations = lazyRetry(() => import("./pages/CAOperations"));
const ProfessionalTax = lazyRetry(() => import("./pages/ProfessionalTax"));
const ClientPortal = lazyRetry(() => import("./pages/ClientPortal"));
const CABilling = lazyRetry(() => import("./pages/CABilling"));

/* -- Loading fallback -- */
function PageLoader() {
  return (
    <div className="min-h-screen flex items-center justify-center">
      <div className="flex flex-col items-center gap-3">
        <div className="w-8 h-8 rounded-lg bg-gradient-to-br from-blue-500 to-purple-600 animate-pulse" />
        <p className="text-sm text-slate-400">Loading...</p>
      </div>
    </div>
  );
}

export default function App() {
  return (
    <I18nextProvider i18n={i18n}>
    <Analytics />
    <Suspense fallback={<PageLoader />}>
    <Routes>
      {/* Public routes */}
      <Route path="/" element={<Landing />} />
      <Route path="/status" element={<StatusPage />} />
      <Route path="/sso/callback" element={<SSOCallback />} />
      <Route path="/login" element={<Login />} />
      <Route path="/signup" element={<Signup />} />
      <Route path="/forgot-password" element={<ForgotPassword />} />
      <Route path="/reset-password" element={<ResetPassword />} />
      <Route path="/invite" element={<InviteAccept />} />
      <Route path="/accept-invite" element={<InviteAccept />} />
      <Route path="/evals" element={<Evals />} />
      <Route path="/pricing" element={<Pricing />} />
      <Route path="/playground" element={<Playground />} />

      {/* Legal / policy pages - required for Stripe activation */}
      <Route path="/support" element={<Support />} />
      <Route path="/contact" element={<Navigate to="/support" replace />} />
      <Route path="/privacy" element={<Privacy />} />
      <Route path="/privacy-policy" element={<Navigate to="/privacy" replace />} />
      <Route path="/terms" element={<Terms />} />
      <Route path="/terms-of-service" element={<Navigate to="/terms" replace />} />
      <Route path="/network-terms" element={<NetworkTerms />} />
      <Route path="/refund" element={<Refund />} />
      <Route path="/refund-policy" element={<Navigate to="/refund" replace />} />
      <Route path="/cancellation" element={<Navigate to="/refund" replace />} />

      {/* Blog / Content pages */}
      <Route path="/blog" element={<Blog />} />
      <Route path="/blog/:slug" element={<BlogPost />} />

      {/* Resource / SEO content pages */}
      <Route path="/docs" element={<Documentation />} />
      <Route path="/docs/:slug" element={<Documentation />} />
      <Route path="/resources" element={<Resources />} />
      <Route path="/resources/:slug" element={<ResourcePage />} />

      {/* Integration workflow */}
      <Route path="/integration-workflow" element={<IntegrationWorkflow />} />
      <Route path="/open-agentic-commerce-protocol" element={<OpenAgenticCommerceProtocol />} />

      {/* Explainer pages */}
      <Route path="/how-grantex-works" element={<HowGrantexWorks />} />

      {/* CA Firms Solution */}
      <Route path="/solutions/ca-firms" element={<CAFirmsSolution />} />

      {/* CxO Solution Pages */}
      <Route path="/solutions/cfo" element={<CFOSolution />} />
      <Route path="/solutions/chro" element={<CHROSolution />} />
      <Route path="/solutions/cmo" element={<CMOSolution />} />
      <Route path="/solutions/coo" element={<COOSolution />} />
      <Route path="/solutions/cbo" element={<CBOSolution />} />

      {/* Google Ads landing pages */}
      <Route path="/solutions/ai-invoice-processing" element={<AdsLanding />} />
      <Route path="/solutions/automated-bank-reconciliation" element={<AdsLanding />} />
      <Route path="/solutions/payroll-automation" element={<AdsLanding />} />

      {/* Dashboard and all app routes - wrapped in Layout + ProtectedRoute */}
      <Route
        path="/dashboard"
        element={
          <ProtectedRoute allowedRoles={ALL_ROLES}>
            <LegacyRedirect to={(role) => defaultLandingForRole(role)} />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/cfo"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo"]}>
            <LegacyRedirect to="/dashboard/insights?view=finance" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/insights"
        element={
          <ProtectedRoute allowedRoles={[...INSIGHTS_ROLES]}>
            <Layout>
              <InsightsDashboard />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/insights/explore/:explorer?"
        element={
          <ProtectedRoute allowedRoles={[...INSIGHTS_ROLES]}>
            <Layout>
              <InsightsExplorer />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/insights/value"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo"]}>
            <Layout>
              <InsightsValue />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/insights/runs/:runId"
        element={
          <ProtectedRoute allowedRoles={[...INSIGHTS_ROLES]}>
            <Layout>
              <InsightsRun />
            </Layout>
          </ProtectedRoute>
        }
      />
      {/* Level 3 entity pages: agents, workflows, connectors, companies, users, cost-centres. */}
      {Object.values(ENTITY_SEGMENTS).map((segment) => (
        <Route
          key={segment}
          path={`/dashboard/insights/${segment}/:id`}
          element={
            <ProtectedRoute allowedRoles={[...INSIGHTS_ROLES]}>
              <Layout>
                <InsightsEntity />
              </Layout>
            </ProtectedRoute>
          }
        />
      ))}
      <Route
        path="/dashboard/insights/downloads"
        element={
          // Scheduled Insights reports may be sent to anyone in the organisation who reads Insights.
          <ProtectedRoute allowedRoles={[...INSIGHTS_ROLES]}>
            <Layout>
              <InsightsDownloads />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/insights/budgets"
        element={
          // Administrators and the CFO change budgets; auditors read them (the API decides).
          <ProtectedRoute allowedRoles={["admin", "cfo", "auditor"]}>
            <Layout>
              <InsightsBudgets />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/insights/bi-access"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <InsightsBiAccess />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/platform"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <PlatformInsights />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/costs"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "ceo"]}>
            <LegacyRedirect to="/dashboard/insights?view=finance" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/marketing-ops"
        element={
          <ProtectedRoute allowedRoles={["admin", "cmo"]}>
            <Layout>
              <MarketingOperations />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/marketing-ops/abm"
        element={
          <ProtectedRoute allowedRoles={["admin", "cmo"]}>
            <Layout>
              <ABMDashboard />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/monitoring"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <Monitoring />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/chat"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo", "domain_lead"]}>
            <Layout>
              <ChatWorkspace />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/cmo"
        element={
          <ProtectedRoute allowedRoles={["admin", "cmo"]}>
            <LegacyRedirect to="/dashboard/marketing-ops" keepQuery />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/commerce-runtime"
        element={
          <ProtectedRoute allowedRoles={["admin", "merchant"]}>
            <Layout>
              <CommerceRuntimeDemo />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/custom-domains"
        element={
          <ProtectedRoute allowedRoles={["admin", "merchant"]}>
            <Layout>
              <CustomDomains />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/sell-everywhere"
        element={
          <ProtectedRoute allowedRoles={["admin", "merchant"]}>
            <Layout>
              <SellEverywhere />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/orders"
        element={
          <ProtectedRoute allowedRoles={["admin", "merchant"]}>
            <Layout>
              <Orders />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/chro"
        element={
          <ProtectedRoute allowedRoles={["admin", "chro"]}>
            <LegacyRedirect to="/dashboard/insights?view=hr" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/coo"
        element={
          <ProtectedRoute allowedRoles={["admin", "coo"]}>
            <LegacyRedirect to="/dashboard/insights?view=operations" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/cbo"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <LegacyRedirect to="/dashboard/insights?view=back_office" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/ceo"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <LegacyRedirect to="/dashboard/insights?view=executive" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/abm"
        element={
          <ProtectedRoute allowedRoles={["admin", "cmo"]}>
            <LegacyRedirect to="/dashboard/marketing-ops/abm" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/report-schedules"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "cmo", "chro", "coo"]}>
            <Layout>
              <ReportScheduler />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/rpa-schedules"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <RPASchedules />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/settings/ai-credentials"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <AICredentials />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/settings/ai-config"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <AIConfig />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/settings/model-gateway"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <ModelGateway />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/settings/guardrails"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <Guardrails />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/observatory"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo", "auditor"]}>
            <LegacyRedirect to={(role) => (role === "admin" || role === "auditor" ? "/dashboard/insights/explore/audit" : "/dashboard/audit")} />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/scopes"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo"]}>
            <LegacyRedirect to="/dashboard/enforce-audit" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/enforce-audit"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo", "auditor"]}>
            <Layout>
              <EnforceAuditLog />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/agents"
        element={
          <ProtectedRoute allowedRoles={AGENT_CREATOR_ROLES}>
            <Layout>
              <Agents />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/agent-catalogue"
        element={
          <ProtectedRoute allowedRoles={AGENT_CREATOR_ROLES}>
            <Layout>
              <AgentCatalogue />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/org-chart"
        element={
          <ProtectedRoute allowedRoles={AGENT_CREATOR_ROLES}>
            <Layout>
              <OrgChart />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/agents/new"
        element={
          <ProtectedRoute allowedRoles={AGENT_CREATOR_ROLES}>
            <Layout>
              <AgentCreate />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/agents/from-sop"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <SOPUpload />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/agents/:id"
        element={
          <ProtectedRoute allowedRoles={AGENT_CREATOR_ROLES}>
            <Layout>
              <AgentDetail />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/workflows"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo"]}>
            <Layout>
              <Workflows />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/workflows/new"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo"]}>
            <Layout>
              <WorkflowCreate />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/workflows/:id"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo"]}>
            <Layout>
              <WorkflowDetail />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/workflows/:id/runs/:runId"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo"]}>
            <Layout>
              <WorkflowRun />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/approvals"
        element={
          <ProtectedRoute allowedRoles={APPROVAL_ROLES}>
            <Layout>
              <Approvals />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/conversations"
        element={
          <ProtectedRoute allowedRoles={SUPERVISOR_ROLES}>
            <Layout>
              <Conversations />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/documents"
        element={
          <ProtectedRoute allowedRoles={APPROVAL_ROLES}>
            <Layout>
              <Documents />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/lineage"
        element={
          <ProtectedRoute allowedRoles={LINEAGE_ROLES}>
            <Layout>
              <Lineage />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/transactions"
        element={
          <ProtectedRoute allowedRoles={["admin", "coo", "auditor", "cfo"]}>
            <Layout>
              <Transactions />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/calls"
        element={
          <ProtectedRoute allowedRoles={["admin", "coo", "auditor"]}>
            <Layout>
              <Calls />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/workbench"
        element={
          <ProtectedRoute allowedRoles={WORKBENCH_ROLES}>
            <Layout>
              <Workbench />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/workbench/:name"
        element={
          <ProtectedRoute allowedRoles={WORKBENCH_ROLES}>
            <Layout>
              <Workbench />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/workbench/:name/:tab"
        element={
          <ProtectedRoute allowedRoles={WORKBENCH_ROLES}>
            <Layout>
              <Workbench />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/approvals/cases"
        element={
          <ProtectedRoute allowedRoles={APPROVAL_ROLES}>
            <Layout>
              <GovernedCases />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/approvals/cases/:caseRef"
        element={
          <ProtectedRoute allowedRoles={APPROVAL_ROLES}>
            <Layout>
              <GovernedCaseDetail />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/integrations"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <Integrations />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/connectors"
        element={
          <ProtectedRoute allowedRoles={CONNECTOR_ROLES}>
            <Layout>
              <Connectors />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/prompt-templates"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <PromptTemplates />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/connectors/new"
        element={
          <ProtectedRoute allowedRoles={CONNECTOR_ROLES}>
            <Layout>
              <ConnectorCreate />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/connectors/cmo-vendor-sandbox"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <CMOVendorSandboxConnectors />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/connectors/remote-mcp"
        element={<ProtectedRoute allowedRoles={CONNECTOR_ROLES}><Layout><RemoteMCP /></Layout></ProtectedRoute>}
      />
      <Route path="/dashboard/channels" element={<ProtectedRoute allowedRoles={AGENT_CREATOR_ROLES}><Layout><Channels /></Layout></ProtectedRoute>} />
      <Route
        path="/dashboard/connectors/:id"
        element={
          <ProtectedRoute allowedRoles={CONNECTOR_ROLES}>
            <Layout>
              <ConnectorDetail />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/schemas"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <Schemas />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/tool-registry"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <ToolRegistryPage />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/memory"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <MemoryConsolePage />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/spend"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "auditor"]}>
            <Layout>
              <SpendOperationsPage />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/audit"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo", "auditor"]}>
            <Layout>
              <Audit />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/observability"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <LegacyRedirect to="/dashboard/monitoring" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/access-denied"
        element={
          <ProtectedRoute>
            <Layout>
              <AccessDenied />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/onboarding"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Onboarding />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/sla"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <SLAMonitor />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/sales"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <SalesPipeline />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/knowledge"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "chro", "cmo", "coo"]}>
            <Layout>
              <KnowledgeBase />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/voice-setup"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <VoiceSetup />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/rpa"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <RPAScripts />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/packs"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <IndustryPacks />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/billing"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <Billing />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/billing/callback"
        element={<BillingCallback />}
      />
      <Route
        path="/dashboard/partner"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "coo", "auditor"]}>
            <LegacyRedirect to="/dashboard/insights?view=partner" />
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/ca-operations"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "coo", "auditor"]}>
            <Layout>
              <CAOperations />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/professional-tax"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "coo", "auditor"]}>
            <Layout>
              <ProfessionalTax />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/client-portal"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "coo", "auditor"]}>
            <Layout>
              <ClientPortal />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/ca-billing"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "coo", "auditor"]}>
            <Layout>
              <CABilling />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/companies"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "coo", "auditor"]}>
            <Layout>
              <CompanyDashboard />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/companies/new"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo"]}>
            <Layout>
              <CompanyOnboard />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/companies/:id"
        element={
          <ProtectedRoute allowedRoles={["admin", "cfo", "coo", "auditor"]}>
            <Layout>
              <CompanyDetail />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/security"
        element={
          <ProtectedRoute>
            <Layout>
              <AccountSecurity />
            </Layout>
          </ProtectedRoute>
        }
      />
      <Route
        path="/dashboard/settings"
        element={
          <ProtectedRoute allowedRoles={["admin"]}>
            <Layout>
              <Settings />
            </Layout>
          </ProtectedRoute>
        }
      />

      {/* 404 catch-all */}
      <Route path="*" element={<NotFound />} />
    </Routes>
    <RouteSeo />
    </Suspense>
    </I18nextProvider>
  );
}
