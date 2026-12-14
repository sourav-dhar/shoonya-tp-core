<View>
  <Style>.ant-input { font-size: large; }</Style>
  <View style="font-size: large; display: grid; grid-template: auto/1fr 1fr 1fr; column-gap: 1em">
    <Header size="3" value="$language passage"/>
    <Header size="3" value="Corrected summary"/>
    <Header size="3" value="Draft summary"/>
    <Text name="text" value="$text"/>
    <TextArea name="corrected_summary" toName="text" value="$summary" rows="8" transcription="true" showSubmitButton="true" maxSubmissions="1" editable="false" required="true"/>
    <Text name="summary" value="$summary"/>
  </View>
  <View style="font-size: large; display: grid; grid-template: auto; column-gap: 1em">
    <Header size="3" value="Quality status"/>
    <Choices name="quality_status" toName="text" choice="single-radio" required="true">
      <Choice value="Good" selected="true"/>
      <Choice value="Corrected"/>
      <Choice value="Source unclear"/>
      <Choice value="Inappropriate"/>
    </Choices>
  </View>
</View>
