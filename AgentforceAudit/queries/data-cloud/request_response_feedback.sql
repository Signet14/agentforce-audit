SELECT
  GenAIGatewayRequest__dlm.prompt__c AS input_prompt,
  GenAIGeneration__dlm.responseText__c AS llm_response,
  GenAIFeedback__dlm.feedback__c AS feedback
FROM
  GenAIGatewayRequest__dlm,
  GenAIGatewayResponse__dlm,
  GenAIGeneration__dlm,
  GenAIFeedback__dlm
WHERE
  GenAIGatewayRequest__dlm.gatewayRequestId__c = GenAIGatewayResponse__dlm.generationRequestId__c
  AND GenAIGatewayResponse__dlm.generationResponseId__c = GenAIGeneration__dlm.generationResponseId__c
  AND GenAIGeneration__dlm.generationId__c = GenAIFeedback__dlm.generationId__c
LIMIT 50
