SELECT
  GenAIGatewayRequestTag__dlm.tag__c AS tag_name,
  GenAIGatewayRequestTag__dlm.tagValue__c AS tag_value,
  COUNT(*) AS request_count
FROM
  GenAIGatewayRequestTag__dlm
WHERE
  GenAIGatewayRequestTag__dlm.tag__c IN (
    'prompt_template_dev_name',
    'org_has_ai_trust_pii_masking_enabled',
    'org_has_ai_trust_perms'
  )
GROUP BY
  GenAIGatewayRequestTag__dlm.tag__c,
  GenAIGatewayRequestTag__dlm.tagValue__c
ORDER BY
  request_count DESC
LIMIT 100
