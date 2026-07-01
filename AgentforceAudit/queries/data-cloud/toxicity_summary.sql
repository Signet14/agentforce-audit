SELECT
  GenAIGeneration__dlm.responseText__c AS llm_response,
  GenAIContentQuality__dlm.isToxicityDetected__c AS is_toxic
FROM
  GenAIGeneration__dlm,
  GenAIContentQuality__dlm
WHERE
  GenAIContentQuality__dlm.parent__c = GenAIGeneration__dlm.generationId__c
  AND GenAIContentQuality__dlm.isToxicityDetected__c = 'true'
LIMIT 25
