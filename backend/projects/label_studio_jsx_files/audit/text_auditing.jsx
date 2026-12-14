<View>
  <Style>.ant-input { font-size: large; }</Style>
  <View style="font-size: large; display: grid; grid-template: auto/1fr 1fr; column-gap: 1em">
    <Header size="3" value="$language paragraph"/>
    <Header size="3" value="Corrected text (fix junk, mixed languages, digits)"/>
    <Text name="text" value="$text"/>
    <TextArea name="corrected_text" toName="text" value="$text" rows="10" transcription="true" showSubmitButton="true" maxSubmissions="1" editable="false" required="true"/>
  </View>
  <View style="font-size: large; display: grid; grid-template: auto; column-gap: 1em">
    <Header size="3" value="Automatic checks"/>
    <Text name="auto_flags" value="$auto_flags"/>
  </View>
  <View style="font-size: large; display: grid; grid-template: auto/1fr 1fr; column-gap: 1em">
    <Header size="3" value="Issues found (tick all that apply)"/>
    <Header size="3" value="Verdict"/>
    <Choices name="issues" toName="text" choice="multiple" required="false">
      <Choice value="Mixed languages"/>
      <Choice value="Wrong script"/>
      <Choice value="Digits or numbers"/>
      <Choice value="Junk or garbled characters"/>
      <Choice value="Truncated or incomplete"/>
      <Choice value="Machine-generated looking"/>
      <Choice value="Other"/>
    </Choices>
    <Choices name="verdict" toName="text" choice="single-radio" required="true">
      <Choice value="Pass" selected="true"/>
      <Choice value="Needs fixing"/>
      <Choice value="Reject"/>
    </Choices>
  </View>
</View>
