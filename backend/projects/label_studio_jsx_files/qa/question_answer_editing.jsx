<View>
  <Style>.ant-input { font-size: large; }</Style>
  <View style="font-size: large; display: grid; grid-template: auto/1fr 1fr; column-gap: 1em">
    <Header size="3" value="$language question (draft)"/>
    <Header size="3" value="Corrected question"/>
    <Text name="question" value="$question"/>
    <TextArea name="corrected_question" toName="question" value="$question" rows="3" transcription="true" showSubmitButton="true" maxSubmissions="1" editable="false" required="true"/>
    <Header size="3" value="Answer (draft)"/>
    <Header size="3" value="Corrected answer"/>
    <Text name="answer" value="$answer"/>
    <TextArea name="corrected_answer" toName="question" value="$answer" rows="6" transcription="true" showSubmitButton="true" maxSubmissions="1" editable="false" required="true"/>
  </View>
  <View style="font-size: large; display: grid; grid-template: auto; column-gap: 1em">
    <Header size="3" value="Context (if any)"/>
    <Text name="context" value="$context"/>
  </View>
  <View style="font-size: large; display: grid; grid-template: auto; column-gap: 1em">
    <Header size="3" value="Quality status"/>
    <Choices name="quality_status" toName="question" choice="single-radio" required="true">
      <Choice value="Correct" selected="true"/>
      <Choice value="Corrected"/>
      <Choice value="Unclear question"/>
      <Choice value="Inappropriate"/>
    </Choices>
  </View>
</View>
