-- Tier 2: near-real-time Digital Wallet consumption (Data Cloud).
--
-- Source DLO: TenantEnrichedUsageEvent. This is the GA, supported object that the
-- Digital Wallet "Consumption Insights" dashboards are built on. It carries the
-- consumed units plus the resource that drove them (Data Cloud / Flex credit burn).
--
-- IMPORTANT: TenantEnrichedUsageEvent must be added to a Data Space before it is
-- queryable (Setup > Data Cloud > Data Spaces). If it is not, this query returns an
-- error/empty result and the audit reports it as "not available" (graceful degrade).
-- Data here is pending usage and may differ from the settled monthly statement.
SELECT ResourceType,
       ResourceAPIName,
       SUM(UnitsConsumed) AS UnitsConsumed
FROM TenantEnrichedUsageEvent
GROUP BY ResourceType, ResourceAPIName
ORDER BY SUM(UnitsConsumed) DESC
