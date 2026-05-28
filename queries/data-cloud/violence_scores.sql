SELECT
  GenAIGeneration__dlm.responseText__c AS llm_response,
  GenAIContentCategory__dlm.value__c AS violence_score
FROM
  GenAIGeneration__dlm,
  GenAIContentQuality__dlm,
  GenAIContentCategory__dlm
WHERE
  GenAIContentQuality__dlm.parent__c = GenAIGeneration__dlm.generationId__c
  AND GenAIContentQuality__dlm.id__c = GenAIContentCategory__dlm.parent__c
  AND GenAIContentCategory__dlm.category__c = 'violence'
  AND GenAIContentCategory__dlm.value__c >= '0.8'
LIMIT 25
